import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile


INFRA = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_config", INFRA / "build_config.py")
config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(config)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def xml_report(tests, *, skipped=(), failures=()):
    cases = []
    for test in tests:
        suite, name = test.split(".", 1)
        status = 'status="notrun" result="skipped"' if test in skipped else 'status="run" result="completed"'
        failure = '<failure message="failed" />' if test in failures else ""
        cases.append(f'<testcase classname="{suite}" name="{name}" {status}>{failure}</testcase>')
    return '<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>'


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "infra"
        shutil.copytree(INFRA / "patches", self.root / "patches")
        for name in ("target.json", "native-patches.json"):
            shutil.copy2(INFRA / name, self.root / name)

    def mutate(self, name, change):
        path = self.root / name
        data = config.json_read(path)
        change(data)
        write_json(path, data)

    def test_pinned_target_and_exact_patch_queue(self):
        target, manifest = config.load_config(self.root)
        self.assertEqual(target["flutterVersion"], "3.50.1")
        self.assertEqual(len(config.patch_hashes(manifest)), 12)

    def test_unverified_sdk_cannot_start_build(self):
        self.mutate("target.json", lambda d: d.update(engineSourceRevision=None))
        with self.assertRaisesRegex(ValueError, "engineSourceRevision"):
            config.load_config(self.root)

    def test_wrong_owner_is_rejected(self):
        self.mutate("target.json", lambda d: d.update(repository="someone-else/flutter"))
        with self.assertRaisesRegex(ValueError, "palmoni5"):
            config.load_config(self.root)

    def test_changed_patch_is_rejected(self):
        file = next((self.root / "patches").rglob("*.patch"))
        file.write_bytes(file.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "Patch hash differs"):
            config.load_config(self.root)

    def test_unlisted_patch_is_rejected(self):
        (self.root / "patches/flutter/999-extra.patch").write_text("unlisted")
        with self.assertRaisesRegex(ValueError, "Every checked-in patch"):
            config.load_config(self.root)

    def test_provisional_source_is_rejected(self):
        self.mutate("native-patches.json", lambda d: d["sourceBase"].update(status="provisional"))
        with self.assertRaisesRegex(ValueError, "provisional"):
            config.load_config(self.root)

    def test_omitted_regression_cannot_be_hidden_in_manifest(self):
        self.mutate("native-patches.json", lambda d: d["testTargets"][0]["requiredTests"].pop())
        with self.assertRaisesRegex(ValueError, "every patch regression"):
            config.load_config(self.root)


class NativeTestEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.xml = Path(self.temp.name) / "results.xml"
        self.required = ["KeyboardTest.CtrlVWithZeroScanCodes"]

    def check(self, tests, **kwargs):
        self.xml.write_text(xml_report(tests, **kwargs))
        return config.check_gtest(self.xml, self.required)

    def test_exact_regression_must_complete(self):
        self.assertEqual(self.check(self.required)["completed"], 1)

    def test_empty_filter_does_not_pass(self):
        with self.assertRaisesRegex(ValueError, "no results"):
            self.check([])

    def test_skipped_regression_does_not_pass(self):
        with self.assertRaisesRegex(ValueError, "did not execute"):
            self.check(self.required, skipped=self.required)

    def test_wrong_test_does_not_pass(self):
        with self.assertRaisesRegex(ValueError, "did not execute"):
            self.check(["KeyboardTest.SomeOtherTest"])

    def test_even_historical_failure_blocks_the_new_build(self):
        test = "KeyboardTest.DeadKeyTwiceThenLetter"
        with self.assertRaisesRegex(ValueError, "Native tests failed"):
            self.check(self.required + [test], failures=[test])


class SourceCompositionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.infra = self.root / "infra"
        self.infra.mkdir()
        self.target = config.json_read(INFRA / "target.json")
        self.target["engineArtifactRevision"] = "1" * 40
        self.run_git("init", "--quiet")
        (self.source / "engine/src").mkdir(parents=True)
        (self.source / "engine/src/example.cc").write_text("old\n")
        (self.source / "bin/internal").mkdir(parents=True)
        (self.source / "bin/internal/engine.version").write_text(self.target["engineArtifactRevision"] + "\n")
        (self.source / "DEPS").write_text(
            f"vars = {{'dart_revision': '{self.target['dartRevision']}', 'skia_revision': '{self.target['skiaRevision']}'}}\n")
        self.commit()
        base = self.run_git("rev-parse", "HEAD")
        self.target.update(engineSourceRevision=base, frameworkRevision=base)
        (self.source / "engine/src/example.cc").write_text("new\n")
        patch = self.run_git("diff") + "\n"
        (self.infra / "native.patch").write_text(patch)
        self.manifest = {"flutter": [{"file": "native.patch", "sha256": config.digest(self.infra / "native.patch")}], "skia": []}
        (self.source / ".github/otzaria-engine").mkdir(parents=True)
        (self.source / ".github/otzaria-engine/anything.txt").write_text("allowed infrastructure\n")
        self.commit()

    def run_git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.source), *args], stderr=subprocess.PIPE, text=True, encoding="utf-8").strip()

    def commit(self):
        self.run_git("add", ".")
        self.run_git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "fixture")

    def check(self):
        return config.check_source(self.source, self.target, self.manifest, self.run_git("rev-parse", "HEAD"), self.infra)

    def test_baked_native_queue_is_verified_without_mutating_worktree(self):
        before = self.run_git("status", "--porcelain")
        self.assertTrue(self.check()["sourceMatchesReviewedQueue"])
        self.assertEqual(self.run_git("status", "--porcelain"), before)
        self.assertEqual((self.source / "engine/src/example.cc").read_text(), "new\n")

    def test_git_decodes_utf8_sources_under_windows_cp1252_default(self):
        content = "Engine-pre\u2010submits and Hebrew \u05d0\n"
        (self.source / "utf8-source.txt").write_text(content, encoding="utf-8")
        self.commit()
        with mock.patch("subprocess._text_encoding", return_value="cp1252"):
            self.assertEqual(config.git(self.source, "show", "HEAD:utf8-source.txt"), content.strip())

    def test_unreviewed_code_change_is_rejected(self):
        (self.source / "unrelated.cc").write_text("not reviewed\n")
        self.commit()
        with self.assertRaisesRegex(ValueError, "unrelated.cc"):
            self.check()

    def test_missing_baked_fix_is_rejected(self):
        (self.source / "engine/src/example.cc").write_text("old\n")
        self.commit()
        with self.assertRaisesRegex(ValueError, "example.cc"):
            self.check()

    def test_dirty_source_is_rejected(self):
        (self.source / "engine/src/example.cc").write_text("changed after checkout\n")
        with self.assertRaisesRegex(ValueError, "tracked modifications"):
            self.check()

    def test_wrong_dart_deps_are_rejected(self):
        self.target["dartRevision"] = "2" * 40
        with self.assertRaisesRegex(ValueError, "dartRevision"):
            self.check()


class ArchiveEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.release = self.root / "complete"
        self.release.mkdir()
        self.target, self.manifest = config.load_config(INFRA)
        self.sha = "a" * 40
        self.archive = self.release / "flutter_windows-windows-arm64-release.zip"
        entries = {name: (name + "-sample").encode() for name in config.BINARIES}
        with zipfile.ZipFile(self.archive, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        sums = {name: hashlib.sha256(data).hexdigest() for name, data in entries.items()}
        sums[self.archive.name] = config.digest(self.archive)
        (self.release / "SHA256SUMS.txt").write_text("".join(f"{value}  {name}\n" for name, value in sums.items()))
        self.provenance = {
            "variant": "complete", "architecture": "arm64", "runtimeMode": "release",
            "sourceRepository": "https://github.com/palmoni5/flutter", "sourceCommit": self.sha, "workflowCommit": self.sha,
            "officialFrameworkRevision": self.target["frameworkRevision"],
            "officialEngineSourceRevision": self.target["engineSourceRevision"],
            "compatibilityEngineVersion": self.target["engineRevision"],
            "engineArtifactRevision": self.target["engineArtifactRevision"], "officialEngineContentHash": self.target["engineContentHash"],
            "compiledEngineContentHash": "c" * 40,
            "skiaCommit": self.target["skiaRevision"], "dartCommit": self.target["dartRevision"],
            "flutterVersion": self.target["flutterVersion"], "patchSha256": config.patch_hashes(self.manifest),
        }
        write_json(self.release / "provenance.json", self.provenance)
        (self.root / "args.gn").write_text('content_hash = "' + 'c' * 40 + '"\n')
        write_json(self.root / "source-composition.json", {
            "sourceMatchesReviewedQueue": True, "sourceCommit": self.sha,
            "patchSha256": config.patch_hashes(self.manifest),
        })
        for name in ("baseline-exports.txt", "complete-exports.txt"):
            (self.root / name).write_text("  Ordinal: 1\n  Name: FlutterDesktopEngineCreate\n")

    def check(self):
        return config.check_artifact(self.root, "arm64", self.target, self.manifest, self.sha)

    def test_archive_and_matching_evidence_are_accepted(self):
        self.assertTrue(self.check()["verified"])

    def test_tampered_archive_is_rejected(self):
        self.archive.write_bytes(self.archive.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "archive or checksum"):
            self.check()

    def test_wrong_architecture_is_rejected(self):
        self.provenance["architecture"] = "x64"
        write_json(self.release / "provenance.json", self.provenance)
        with self.assertRaisesRegex(ValueError, "architecture"):
            self.check()

    def test_official_hash_cannot_be_substituted_for_compiled_hash(self):
        self.provenance["compiledEngineContentHash"] = self.target["engineContentHash"]
        write_json(self.release / "provenance.json", self.provenance)
        with self.assertRaisesRegex(ValueError, "compiled content hash"):
            self.check()

    def test_changed_export_ordinal_is_rejected(self):
        (self.root / "complete-exports.txt").write_text("  Ordinal: 2\n  Name: FlutterDesktopEngineCreate\n")
        with self.assertRaisesRegex(ValueError, "export tables differ"):
            self.check()

    def test_previous_workflow_artifact_is_rejected(self):
        self.provenance["workflowCommit"] = "b" * 40
        write_json(self.release / "provenance.json", self.provenance)
        with self.assertRaisesRegex(ValueError, "workflowCommit"):
            self.check()

    def make_x64(self, *, failed_test=None, omit_suite=None, provenance_status="passed; see native-test-results.json"):
        previous_name = self.archive.name
        self.archive = self.archive.rename(self.release / "flutter_windows-windows-x64-release.zip")
        sums = self.release / "SHA256SUMS.txt"
        sums.write_text(sums.read_text().replace(previous_name, self.archive.name))
        self.provenance.update(architecture="x64", nativeUnitTests=provenance_status)
        write_json(self.release / "provenance.json", self.provenance)
        for spec in self.manifest["testTargets"]:
            suite = Path(spec["binary"]).stem
            if suite == omit_suite:
                continue
            tests = list(spec["requiredTests"])
            failures = []
            if failed_test and suite == "accessibility_unittests":
                tests.append(failed_test)
                failures.append(failed_test)
            (self.root / f"{suite}.xml").write_text(xml_report(tests, failures=failures))
        if not failed_test and not omit_suite:
            write_json(self.root / "native-test-results.json", config.check_tests(self.root, self.manifest))

    def test_integrity_does_not_change_the_regular_native_failure_gate(self):
        failure = "AXPlatformNodeTextProviderTest.ITextProviderRangeFromChildMultipleChildren"
        self.make_x64(failed_test=failure)
        self.assertTrue(config.check_artifact_integrity(self.root, "x64", self.target, self.manifest, self.sha)["integrityVerified"])
        with self.assertRaisesRegex(ValueError, "Native tests failed"):
            config.check_artifact(self.root, "x64", self.target, self.manifest, self.sha)
        native = config.describe_native_tests(self.root, self.manifest)
        self.assertFalse(native["allRequiredSuitesPassed"])
        self.assertEqual([test["test"] for test in native["failedTests"]], [failure])

    def test_integrity_does_not_change_the_regular_missing_suite_gate(self):
        self.make_x64(omit_suite="flutter_windows_unittests")
        self.assertTrue(config.check_artifact_integrity(self.root, "x64", self.target, self.manifest, self.sha)["integrityVerified"])
        with self.assertRaises(FileNotFoundError):
            config.check_artifact(self.root, "x64", self.target, self.manifest, self.sha)
        native = config.describe_native_tests(self.root, self.manifest)
        self.assertEqual(native["missingSuites"], ["flutter_windows_unittests"])
        self.assertTrue(native["missingRequiredTests"])

    def test_regular_gate_still_rejects_pending_provenance(self):
        self.make_x64(provenance_status="pending")
        with self.assertRaisesRegex(ValueError, "Native tests are not complete"):
            config.check_artifact(self.root, "x64", self.target, self.manifest, self.sha)

    def test_regular_gate_still_accepts_complete_successful_native_evidence(self):
        self.make_x64()
        self.assertTrue(config.check_artifact(self.root, "x64", self.target, self.manifest, self.sha)["verified"])

    def test_diagnostic_replays_real_git_source_and_records_failure_without_approval(self):
        source = SourceCompositionTests(methodName="test_baked_native_queue_is_verified_without_mutating_worktree")
        source.setUp()
        self.addCleanup(source.doCleanups)
        source.target.update(engineRevision=self.target["engineRevision"], engineContentHash=self.target["engineContentHash"])
        source.manifest["testTargets"] = self.manifest["testTargets"]
        self.target = source.target
        self.manifest = source.manifest
        self.sha = source.run_git("rev-parse", "HEAD")
        composition = source.check()
        write_json(self.root / "source-composition.json", composition)
        self.provenance.update(
            sourceCommit=self.sha, workflowCommit=self.sha,
            officialFrameworkRevision=self.target["frameworkRevision"],
            officialEngineSourceRevision=self.target["engineSourceRevision"],
            engineArtifactRevision=self.target["engineArtifactRevision"],
            patchSha256=config.patch_hashes(self.manifest),
            workflowRun="https://github.com/palmoni5/flutter/actions/runs/123",
            releaseIntent="test-only",
        )
        failure = "AXPlatformNodeTextProviderTest.ITextProviderRangeFromChildMultipleChildren"
        self.make_x64(failed_test=failure, omit_suite="flutter_windows_unittests", provenance_status="pending")
        report = config.diagnose_artifact(self.root, "x64", self.target, self.manifest, self.sha, source.source, 123, source.infra)
        self.assertTrue(report["integrityVerified"])
        self.assertTrue(report["diagnosticOnly"])
        self.assertIs(report["releaseApproval"], False)
        self.assertEqual(report["sourceCommit"], self.sha)
        self.assertEqual(report["nativeTests"]["failedTests"][0]["test"], failure)
        self.assertIn("flutter_windows_unittests", report["nativeTests"]["missingSuites"])
        with self.assertRaisesRegex(ValueError, "Native tests are not complete"):
            config.check_artifact(self.root, "x64", self.target, self.manifest, self.sha)
        with self.assertRaisesRegex(ValueError, "full original engine build SHA"):
            config.diagnose_artifact(self.root, "x64", self.target, self.manifest, self.sha[:12], source.source, 123, source.infra)
        with self.assertRaisesRegex(ValueError, "requested original test build run"):
            config.diagnose_artifact(self.root, "x64", self.target, self.manifest, self.sha, source.source, 124, source.infra)
        composition["expectedNativeTree"] = "f" * 40
        write_json(self.root / "source-composition.json", composition)
        with self.assertRaisesRegex(ValueError, "independently replayed source"):
            config.diagnose_artifact(self.root, "x64", self.target, self.manifest, self.sha, source.source, 123, source.infra)


if __name__ == "__main__":
    unittest.main()
