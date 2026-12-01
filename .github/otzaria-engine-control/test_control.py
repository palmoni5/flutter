import copy
import json
import locale
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

import control


def fixture_xml(spec, *, failed=False, skipped=False):
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    names = set(spec["requiredTests"])
    names.update(f"{name}.RepresentativeCase" for name in spec["requiredSuites"])
    for index, name in enumerate(sorted(names)):
        classname, case = name.rsplit(".", 1)
        item = ET.SubElement(suite, "testcase", classname=classname, name=case, status="run", result="completed")
        if failed and index == 0:
            ET.SubElement(item, "failure", message="Expected U+FFFC; received no embedded object").text = "fixture assertion"
        if skipped and name == spec["requiredTests"][0]:
            item.set("result", "skipped")
    return ET.tostring(root, encoding="unicode")


class MeasurementGuards(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="engine-control-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.target = control.load_target()
        self.xml = self.root / "tests.xml"

    def test_failure_is_preserved_as_measurement_and_never_declared_passed(self):
        spec = control.TEST_TARGETS[0]
        self.xml.write_text(fixture_xml(spec, failed=True), encoding="utf-8")
        result = control.inspect_gtest(self.xml, 1, spec)
        self.assertTrue(result["measurementComplete"])
        self.assertFalse(result["allTestsPassed"])
        self.assertEqual(len(result["failures"]), 1)
        self.assertIn("U+FFFC", result["failures"][0]["message"])

    def test_completed_passing_suite(self):
        spec = control.TEST_TARGETS[1]
        self.xml.write_text(fixture_xml(spec), encoding="utf-8")
        result = control.inspect_gtest(self.xml, 0, spec)
        self.assertTrue(result["measurementComplete"])
        self.assertTrue(result["allTestsPassed"])

    def test_empty_missing_and_skipped_required_tests_are_not_complete(self):
        spec = control.TEST_TARGETS[0]
        for xml in ("<testsuites/>", fixture_xml(spec, skipped=True), fixture_xml(control.TEST_TARGETS[1])):
            with self.subTest(xml=xml[:50]), self.assertRaises(ValueError):
                self.xml.write_text(xml, encoding="utf-8")
                control.inspect_gtest(self.xml, 0, spec)
        with self.assertRaises(FileNotFoundError):
            control.inspect_gtest(self.root / "missing.xml", 0, spec)

    def test_crash_or_inconsistent_exit_code_is_not_an_assertion_measurement(self):
        spec = control.TEST_TARGETS[0]
        for failed, code in ((False, 1), (True, 0), (True, 2), (False, 3221225477)):
            with self.subTest(failed=failed, code=code), self.assertRaises(ValueError):
                self.xml.write_text(fixture_xml(spec, failed=failed), encoding="utf-8")
                control.inspect_gtest(self.xml, code, spec)

    def run_suites(self, *, first_build_fails=False, first_test_fails=False):
        out = self.root / "evidence"
        out.mkdir()
        build = self.root / "engine/src/out/host_release"
        build.mkdir(parents=True)
        calls = []
        for spec in control.TEST_TARGETS:
            (build / f"{spec['target']}.exe").touch()

        def runner(command, path, cwd):
            calls.append(command)
            if str(command[0]).endswith("ninja.exe"):
                return 1 if first_build_fails and command[-1] == control.TEST_TARGETS[0]["target"] else 0
            spec = next(spec for spec in control.TEST_TARGETS if str(command[0]).endswith(f"{spec['target']}.exe"))
            failed = first_test_fails and spec == control.TEST_TARGETS[0]
            (out / f"{spec['target']}.xml").write_text(fixture_xml(spec, failed=failed), encoding="utf-8")
            return 1 if failed else 0

        report = {"suites": [], "measurementComplete": False}
        control.collect_suites(self.root, out, report, runner=runner)
        self.assertEqual(json.loads((out / "measurement.json").read_text())["suites"], report["suites"])
        return report["suites"], calls

    def test_second_binary_runs_after_first_assertion_failure(self):
        results, calls = self.run_suites(first_test_fails=True)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(item["measurementComplete"] for item in results))
        self.assertFalse(results[0]["allTestsPassed"])
        self.assertTrue(results[1]["allTestsPassed"])

    def test_second_binary_runs_after_first_build_failure_without_false_green(self):
        results, calls = self.run_suites(first_build_fails=True)
        self.assertEqual(len(calls), 3)
        self.assertFalse(results[0]["measurementComplete"])
        self.assertIn("Could not build", results[0]["measurementError"])
        self.assertTrue(results[1]["measurementComplete"])

    def test_gn_identity_and_dart_snapshot_hash_are_checked(self):
        values = {
            "engine_version": self.target["engineRevision"],
            "content_hash": self.target["engineContentHash"],
            "dart_version": self.target["dartRevision"],
            "skia_version": self.target["skiaRevision"],
            "dart_sdk_verification_hash": self.target["dartRevision"][:10],
            "target_cpu": "x64", "flutter_runtime_mode": "release",
        }
        path = self.root / "args.gn"
        original = "\n".join(f'{key} = "{value}"' for key, value in values.items()) + "\n"
        path.write_text(original, encoding="utf-8")
        control.check_gn(path, self.target)
        for text in (original.replace(self.target["dartRevision"][:10], "0000000000"), original + "enable_lto = true\n", original.replace('"release"', '"debug"')):
            with self.subTest(text=text[:50]), self.assertRaises(ValueError):
                path.write_text(text, encoding="utf-8")
                control.check_gn(path, self.target)

    def test_official_stamp_drift_is_rejected(self):
        stamp = {"git_revision": self.target["engineSourceRevision"], "content_hash": self.target["engineContentHash"]}
        control.check_stamp(stamp, self.target)
        for key in stamp:
            with self.subTest(key=key), self.assertRaises(ValueError):
                control.check_stamp({**stamp, key: "0" * 40}, self.target)

    def test_malformed_or_nonofficial_target_is_rejected(self):
        for field, value in (("sourceRepository", "https://github.com/palmoni5/flutter.git"), ("engineSourceRevision", "main"), ("repository", "another/flutter"), ("engineRevision", "0" * 40)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                control.write_json(self.root / "target.json", {**self.target, field: value})
                control.load_target(self.root)


class ExactSourceGuards(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="engine-control-git-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "flutter"
        self.source.mkdir()
        self.git(self.source, "init", "-q")
        self.git(self.source, "config", "user.email", "control@example.invalid")
        self.git(self.source, "config", "user.name", "Control test")
        self.git(self.source, "config", "core.autocrlf", "false")
        self.git(self.source, "remote", "add", "origin", control.SOURCE_REPOSITORY)
        self.target = copy.deepcopy(control.load_target())
        for component in ("skia", "dart"):
            path = self.source / "engine/src/flutter/third_party" / component
            path.mkdir(parents=True)
            self.git(path, "init", "-q")
            self.git(path, "config", "user.email", "control@example.invalid")
            self.git(path, "config", "user.name", "Control test")
            (path / "source.cc").write_text("unpatched\n", encoding="utf-8")
            self.git(path, "add", ".")
            self.git(path, "commit", "-qm", component)
            self.target[f"{component}Revision"] = self.git(path, "rev-parse", "HEAD")
        (self.source / ".gitignore").write_text("engine/src/flutter/third_party/\n", encoding="utf-8")
        (self.source / "DEPS").write_text(
            "# UTF-8: ‐ א\n" + "\n".join(f"'{name}_revision': '{self.target[name + 'Revision']}'," for name in ("dart", "skia")), encoding="utf-8"
        )
        pin = self.source / "bin/internal/engine.version"
        pin.parent.mkdir(parents=True)
        pin.write_text(self.target["engineArtifactRevision"] + "\n", encoding="utf-8")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-qm", "official fixture")
        head = self.git(self.source, "rev-parse", "HEAD")
        self.target.update(engineSourceRevision=head, frameworkRevision=head)

    def git(self, source, *args):
        return control.git(source, *args)

    def test_clean_exact_source_and_dependencies_are_proven(self):
        result = control.check_source(self.source, self.target, dependencies=True)
        self.assertEqual(result["sourceCommit"], self.target["engineSourceRevision"])
        self.assertEqual(result["patchesApplied"], [])
        self.assertTrue(result["dependenciesVerified"])

    def test_dirty_flutter_and_skia_are_rejected(self):
        for name in ("DEPS", "engine/src/flutter/third_party/skia/source.cc"):
            path = self.source / name
            original = path.read_bytes()
            path.write_bytes(original + b"patched\n")
            with self.subTest(name=name), self.assertRaises(ValueError):
                control.check_source(self.source, self.target, dependencies=True)
            path.write_bytes(original)

    def test_wrong_head_deps_and_origin_are_rejected(self):
        for field in ("engineSourceRevision", "dartRevision", "skiaRevision", "engineArtifactRevision"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                control.check_source(self.source, {**self.target, field: "0" * 40})
        self.git(self.source, "remote", "set-url", "origin", "https://github.com/palmoni5/flutter.git")
        with self.assertRaisesRegex(ValueError, "official Flutter"):
            control.check_source(self.source, self.target)

    def test_git_text_uses_utf8_under_windows_like_locale(self):
        with mock.patch("subprocess._text_encoding", return_value="cp1252"), mock.patch.object(locale, "getencoding", return_value="cp1252"):
            text = self.git(self.source, "show", "HEAD:DEPS")
        self.assertIn("א", text)
        self.assertIn("‐", text)


if __name__ == "__main__":
    unittest.main()
