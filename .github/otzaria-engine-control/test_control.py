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
        dummy = mock.patch.object(control, "DUMMY_PROJECT_AOT", self.root / "dummy/aot.so")
        dummy.start()
        self.addCleanup(dummy.stop)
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

    def run_suites(self, *, first_build_fails=False, first_test_fails=False, missing_windows_fixture=False):
        out = self.root / "evidence"
        out.mkdir()
        build = self.root / "engine/src/out/host_release"
        build.mkdir(parents=True)
        calls = []
        for spec in control.TEST_TARGETS:
            (build / f"{spec['target']}.exe").touch()
        if not missing_windows_fixture:
            fixture = build / control.WINDOWS_AOT_FIXTURE
            fixture.parent.mkdir(parents=True)
            fixture.write_bytes(b"generated AOT fixture")
        else:
            # A stale staged copy must not hide the missing current-build input.
            (build / "aot.so").write_bytes(b"stale previous phase")

        def runner(command, path, cwd):
            calls.append(command)
            if str(command[0]).endswith("ninja.exe"):
                return 1 if first_build_fails and command[-1] == control.TEST_TARGETS[0]["target"] else 0
            spec = next(spec for spec in control.TEST_TARGETS if str(command[0]).endswith(f"{spec['target']}.exe"))
            if spec["target"] == "flutter_windows_unittests":
                self.assertEqual((build / "aot.so").read_bytes(), b"generated AOT fixture")
            failed = first_test_fails and spec == control.TEST_TARGETS[0]
            (out / f"{spec['target']}.xml").write_text(fixture_xml(spec, failed=failed), encoding="utf-8")
            return 1 if failed else 0

        report = {"suites": [], "measurementComplete": False}
        control.collect_suites(self.root, out, report, runner=runner)
        self.assertEqual(json.loads((out / "measurement.json").read_text(encoding="utf-8"))["suites"], report["suites"])
        return report["suites"], calls

    def test_second_binary_runs_after_first_assertion_failure(self):
        results, calls = self.run_suites(first_test_fails=True)
        self.assertEqual(len(calls), 6)
        self.assertTrue(all(item["measurementComplete"] for item in results))
        self.assertFalse(results[0]["allTestsPassed"])
        self.assertTrue(results[1]["allTestsPassed"])

    def test_second_binary_runs_after_first_build_failure_without_false_green(self):
        results, calls = self.run_suites(first_build_fails=True)
        self.assertEqual(len(calls), 5)
        self.assertFalse(results[0]["measurementComplete"])
        self.assertIn("Could not build", results[0]["measurementError"])
        self.assertTrue(results[1]["measurementComplete"])

    def test_missing_generated_aot_stops_windows_execution_and_marks_incomplete(self):
        results, calls = self.run_suites(missing_windows_fixture=True)
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(item["measurementComplete"] for item in results[:2]))
        self.assertFalse(results[2]["measurementComplete"])
        self.assertIn("Generated Windows AOT fixture is missing", results[2]["measurementError"])
        self.assertNotIn("testExitCode", results[2])

    def test_current_phase_aot_is_copied_to_executable_directory_and_hashed(self):
        build = self.root / "out"
        fixture = build / control.WINDOWS_AOT_FIXTURE
        fixture.parent.mkdir(parents=True)
        previous = None
        for data in (b"baseline AOT", b"custom phase AOT"):
            fixture.write_bytes(data)
            result = control.stage_windows_aot_fixture(build)
            self.assertEqual((build / "aot.so").read_bytes(), data)
            self.assertEqual(result["source"], str(fixture.resolve()))
            self.assertEqual(result["destination"], str((build / "aot.so").resolve()))
            self.assertEqual(result["sha256"], control.digest(fixture))
            self.assertEqual(result["sizeBytes"], len(data))
            self.assertTrue(result["verified"])
            self.assertTrue(control.stage_dummy_project_aot(result)["verified"])
            self.assertEqual(control.DUMMY_PROJECT_AOT.read_bytes(), data)
            if previous:
                self.assertNotEqual(previous, result["sha256"])
            previous = result["sha256"]
        fixture.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "missing or empty"):
            control.stage_windows_aot_fixture(build)

    def test_runtime_bundle_preserves_phase_bytes_dependencies_and_refuses_overwrite(self):
        source = self.root / "source"
        build = source / "engine/src/out/host_release"
        output = self.root / "evidence/baseline"
        output.mkdir(parents=True)
        payload = {
            "args.gn": b'flutter_runtime_mode = "release"\n',
            "icudtl.dat": b"ICU fixture bytes", "d3dcompiler_47.dll": b"D3D compiler bytes",
            "vk_swiftshader.dll": b"SwiftShader bytes", "vk_swiftshader_icd.json": b"{}",
            control.WINDOWS_AOT_FIXTURE: b"generated AOT fixture",
            control.WINDOWS_KERNEL_FIXTURE: b"generated kernel fixture",
            "gen/flutter/shell/platform/windows/_fl_fixture.cc": str(build).encode(),
        }
        payload.update({f"{spec['target']}.exe": (spec["target"] + " baseline").encode() for spec in control.TEST_TARGETS})
        for relative, data in payload.items():
            path = build / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        staged = control.stage_windows_aot_fixture(build)
        proof = {"sourceCommit": self.target["engineSourceRevision"], "trackedSourceClean": True}
        report = {
            "phase": "baseline", "target": self.target, "sourceBeforeBuild": proof, "sourceAfterBuild": proof,
            "measurementComplete": True, "allTestsPassed": False, "requiredTestsPassed": False,
            "gnIdentity": {"flutter_runtime_mode": "release"}, "suites": [],
        }
        for spec in control.TEST_TARGETS:
            report["suites"].append({"target": spec["target"], "executableSha256": control.digest(build / f"{spec['target']}.exe")})
            (output / f"{spec['target']}.xml").write_text(fixture_xml(spec), encoding="utf-8")
        report["suites"][-1]["aotFixture"] = staged
        control.write_json(output / "measurement.json", report)
        artifact = self.root / "runtime-baseline"
        manifest = control.archive_runtime_bundle(source, output, artifact, report, control.TEST_TARGETS)
        paths = {item["path"] for item in manifest["files"]}
        self.assertTrue({f"runtime/{name}" for name in payload}.issubset(paths))
        self.assertIn("evidence/measurement.json", paths)
        self.assertEqual(manifest["tests"], list(control.TEST_TARGETS))
        self.assertFalse(manifest["releaseApproval"])
        self.assertFalse(manifest["allTestsPassed"])
        with self.assertRaisesRegex(ValueError, "absolute and absent"):
            control.restore_runtime_bundle(artifact)
        # A later incremental phase must not replace the archived baseline bytes.
        (build / "common_cpp_unittests.exe").write_bytes(b"custom phase replacement")
        build.rename(build.with_name("later-phase"))
        control.restore_runtime_bundle(artifact)
        for relative, data in payload.items():
            self.assertEqual((build / relative).read_bytes(), data)
        self.assertEqual((build / "aot.so").read_bytes(), b"generated AOT fixture")
        with (artifact / "native-test-runtime.zip").open("ab") as stream:
            stream.write(b"unexpected bytes")
        with self.assertRaisesRegex(ValueError, "hash or size"):
            control.verify_runtime_bundle(artifact)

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

    def test_gn_source_default_precedes_compatibility_override(self):
        values = {
            "engine_version": self.target["comparedCustomBuildCommit"],
            "content_hash": self.target["comparedCustomContentHash"],
            "dart_version": self.target["dartRevision"], "skia_version": self.target["skiaRevision"],
            "dart_sdk_verification_hash": self.target["dartRevision"][:10],
            "target_cpu": "x64", "flutter_runtime_mode": "release",
        }
        path = self.root / "custom-args.gn"
        text = "\n".join(f'{key} = "{value}"' for key, value in values.items()) + "\n"
        text += f'engine_version = "{self.target["engineRevision"]}"\n'
        path.write_text(text, encoding="utf-8")
        control.check_gn(path, self.target, phase="custom")
        path.write_text(text + 'engine_version = "' + "0" * 40 + '"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "engine_version"):
            control.check_gn(path, self.target, phase="custom")

    def test_custom_targets_keep_exact_filters_and_require_patch_cases(self):
        manifest = {"testTargets": [
            {"binary": spec["target"] + ".exe", "filter": spec["filter"], "requiredTests": [f"{spec['requiredSuites'][0]}.NewPatchRegression"]}
            for spec in control.TEST_TARGETS
        ]}
        targets = control.custom_targets(manifest)
        self.assertEqual(len(targets), 3)
        self.assertTrue(all(spec["requiredTests"][0].endswith(".NewPatchRegression") for spec in targets))
        narrowed = copy.deepcopy(manifest)
        narrowed["testTargets"][1]["filter"] = "AXPositionTest.*"
        for invalid in (narrowed, {"testTargets": manifest["testTargets"][:-1]}):
            with self.assertRaises(ValueError):
                control.custom_targets(invalid)

    def test_matching_failure_names_do_not_approve_or_classify_the_failure(self):
        for phase, detail in (("baseline", "first"), ("custom", "different")):
            directory = self.root / phase
            directory.mkdir()
            control.write_json(directory / "measurement.json", {
                "measurementComplete": True, "allTestsPassed": False, "requiredTestsPassed": True,
                "failureNames": ["Suite.Case"], "detail": detail,
            })
        control.compare_measurements(self.root)
        result = control.read_json(self.root / "comparison.json")
        self.assertTrue(result["measurementComplete"])
        self.assertEqual(result["overlappingFailureNames"], ["Suite.Case"])
        self.assertFalse(result["releaseApproval"])
        self.assertIn("not determined automatically", result["failureOriginAssessment"])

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

    def prepare_custom_commit(self):
        baseline = self.target["engineSourceRevision"]
        (self.source / "custom.cc").write_text("reviewed custom fixture\n", encoding="utf-8")
        self.git(self.source, "add", "custom.cc")
        self.git(self.source, "commit", "-qm", "custom fixture")
        self.target["comparedCustomBuildCommit"] = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "checkout", "--detach", baseline)
        output = self.root / "custom-evidence"
        output.mkdir()
        return output

    def local_git_runner(self, command, path, cwd):
        command = [str(item) for item in command]
        if "fetch" in command:
            # Real Git fetch/checkout using a local origin fixture, never the network.
            command[command.index("origin")] = str(self.source)
        result = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        path.write_text(result.stdout, encoding="utf-8")
        return result.returncode

    def test_custom_transition_preserves_build_objects_and_checks_exact_head(self):
        output = self.prepare_custom_commit()
        cache = self.source / "engine/src/out/host_release/preserved.obj"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"baseline object cache")
        control.checkout_custom_source(self.source, self.target, output, runner=self.local_git_runner)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.target["comparedCustomBuildCommit"])
        self.assertEqual(self.git(self.source, "config", "--get", "remote.origin.url"), control.CUSTOM_REPOSITORY)
        self.assertEqual(cache.read_bytes(), b"baseline object cache")
        with self.assertRaisesRegex(ValueError, "baseline checkout"):
            control.checkout_custom_source(self.source, self.target, output, runner=self.local_git_runner)

    def test_custom_transition_rejects_a_dirty_source_before_fetching(self):
        output = self.prepare_custom_commit()
        deps = self.source / "DEPS"
        # Reproduce Windows' cp1252 default without depending on the test host.
        # The fixture contains UTF-8 U+2010 and Hebrew, just like upstream DEPS.
        with mock.patch("pathlib.io.text_encoding", side_effect=lambda encoding, *args: encoding or "cp1252"):
            deps.write_text(deps.read_text(encoding="utf-8") + "\nmodified\n", encoding="utf-8")
        runner = mock.Mock()
        with self.assertRaisesRegex(ValueError, "baseline checkout"):
            control.checkout_custom_source(self.source, self.target, output, runner=runner)
        runner.assert_not_called()

    def test_custom_transition_rejects_a_moving_ref_or_silent_checkout_drift(self):
        output = self.prepare_custom_commit()
        with self.assertRaisesRegex(ValueError, "immutable commit"):
            control.checkout_custom_source(self.source, {**self.target, "comparedCustomBuildCommit": "main"}, output)
        with self.assertRaisesRegex(ValueError, "different revision"):
            control.checkout_custom_source(self.source, self.target, output, runner=lambda *args: 0)


if __name__ == "__main__":
    unittest.main()
