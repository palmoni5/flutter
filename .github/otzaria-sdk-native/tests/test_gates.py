import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("candidate_gates", ROOT / "gates.py")
gates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gates)
CONTROL_SOURCE = Path(os.environ.get("CANDIDATE_CONTROL_SOURCE", ROOT.parents[1].parent / "engine-control-infra"))
control = gates.load_module("paired_control_test", CONTROL_SOURCE / ".github/otzaria-engine-control/control.py")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def ready_policy():
    result = gates.read_json(ROOT / "candidate-policy.json")
    result["enabled"] = True
    result["control"]["artifact"] = {"id": 123, "name": "otzaria-baseline-and-custom-native-x64", "sha256": "a" * 64}
    for arch in ("x64", "arm64"):
        result["runtime"]["artifacts"][arch] = {"id": 456, "name": f"otzaria-engine-diagnostic-runtime-{arch}", "sha256": "b" * 64}
    result["reviewedBaselineFailures"] = []
    return result


class CandidateNativeGateTests(unittest.TestCase):
    historical = "AXPlatformNodeTextProviderTest.ITextProviderRangeFromChildMultipleChildren"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.policy = ready_policy()
        self.target, self.manifest = gates.native.load_config()
        self.control_target = {**self.target, "comparedCustomBuildCommit": gates.CUSTOM, "comparedCustomContentHash": gates.COMPILED_CONTENT}
        self.baseline = self.make_phase("baseline")
        self.custom = self.make_phase("custom")
        self.finish_pair()

    def source_proof(self, phase):
        if phase == "baseline":
            return {"sourceCommit": gates.ENGINE, "trackedSourceClean": True, "patchesApplied": [], "dependenciesVerified": True,
                    "dependencies": {name: self.target[name + "Revision"] for name in ("dart", "skia")}}
        return {"sourceCommit": gates.CUSTOM, "engineSourceRevision": gates.ENGINE, "sourceMatchesReviewedQueue": True,
                "expectedNativeTree": gates.NATIVE_TREE, "patchSha256": gates.native.patch_hashes(self.manifest),
                "dartRevision": self.target["dartRevision"], "skiaRevision": self.target["skiaRevision"],
                "skiaPatchedFiles": {entry["path"]: entry["patchedSha256"] for entry in self.manifest["files"]["skia"]}}

    def make_phase(self, phase, failing=(), detail="original assertion"):
        specs = control.TEST_TARGETS if phase == "baseline" else control.custom_targets(self.manifest)
        report = {"schemaVersion": 1, "phase": phase, "target": self.control_target, "measurementComplete": True,
                  "releaseApproval": False, "workflowCommit": self.policy["control"]["workflowCommit"],
                  "workflowRun": f"https://github.com/palmoni5/flutter/actions/runs/{self.policy['control']['runId']}",
                  "sourceBeforeBuild": self.source_proof(phase), "sourceAfterBuild": self.source_proof(phase),
                  "runnerImage": "same-runner-image", "visualCppVersion": "14.44.35207", "windowsSdkVersion": "10.0.22621.0",
                  "gnIdentity": {"engine_version": gates.ENGINE,
                                 "content_hash": self.target["engineContentHash"] if phase == "baseline" else gates.COMPILED_CONTENT,
                                 "dart_version": self.target["dartRevision"], "skia_version": self.target["skiaRevision"],
                                 "dart_sdk_verification_hash": self.target["dartRevision"][:10], "target_cpu": "x64", "flutter_runtime_mode": "release"},
                  "suites": []}
        for item in specs:
            names = set(item["requiredTests"]) | {name + ".FixtureCase" for name in item["requiredSuites"]}
            if item["target"] == "accessibility_unittests":
                names |= {self.historical, "AXPositionTest.UnexpectedRegression"}
            root = ET.Element("testsuites")
            suite = ET.SubElement(root, "testsuite")
            has_failure = False
            for name in sorted(names):
                classname, test_name = name.split(".", 1)
                case = ET.SubElement(suite, "testcase", classname=classname, name=test_name, status="run", result="completed")
                if name in failing:
                    ET.SubElement(case, "failure", message=f"{phase} path: {detail}").text = detail
                    has_failure = True
            path = self.directory / phase / f"{item['target']}.xml"
            path.parent.mkdir(parents=True, exist_ok=True)
            ET.ElementTree(root).write(path)
            exit_code = int(has_failure)
            report["suites"].append({"target": item["target"], "filter": item["filter"], "buildExitCode": 0,
                                     "testExitCode": exit_code, **control.inspect_gtest(path, exit_code, item)})
        report["allTestsPassed"] = all(suite["allTestsPassed"] for suite in report["suites"])
        report["requiredTestsPassed"] = all(suite["requiredTestsPassed"] for suite in report["suites"])
        report["failureNames"] = sorted({f["test"] for suite in report["suites"] for f in suite["failures"]})
        (self.directory / phase / "args.gn").write_text(
            "\n".join(f'{key} = "{value}"' for key, value in report["gnIdentity"].items()) + "\n", encoding="utf-8")
        write_json(self.directory / phase / "measurement.json", report)
        return report

    def finish_pair(self):
        control.compare_measurements(self.directory)
        write_json(self.directory / "custom/source-transition.json", {"complete": True, "releaseApproval": False,
                   "baselineSource": self.source_proof("baseline"), "customSource": self.source_proof("custom")})

    def run_gate(self):
        return gates.validate_control(self.directory, self.policy, self.target, self.manifest, control)

    def reviewed_pair(self):
        self.baseline = self.make_phase("baseline", [self.historical])
        self.custom = self.make_phase("custom", [self.historical])
        self.finish_pair()
        self.policy["reviewedBaselineFailures"] = [{"test": self.historical,
            "baselineSignature": gates.failure_signatures(self.baseline)[self.historical],
            "customSignature": gates.failure_signatures(self.custom)[self.historical],
            "assessment": "Fixture review of the exact baseline and custom assertion bytes"}]

    def test_completed_passing_measurements_allow_candidate_without_release_approval(self):
        result = self.run_gate()
        self.assertTrue(result["allNativeTestsPassed"])
        self.assertFalse(result["releaseApproval"])

    def test_reviewed_existing_failure_is_recorded_as_failure_not_converted_to_pass(self):
        self.reviewed_pair()
        result = self.run_gate()
        self.assertFalse(result["allNativeTestsPassed"])
        self.assertEqual(result["customFailureNames"], [self.historical])
        self.assertTrue(result["requiredCustomTestsPassed"])
        self.assertFalse(result["releaseApproval"])

    def test_same_failure_name_without_exact_review_is_rejected(self):
        self.reviewed_pair()
        self.policy["reviewedBaselineFailures"] = []
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            self.run_gate()

    def test_changed_assertion_detail_cannot_reuse_prior_baseline_review(self):
        self.reviewed_pair()
        self.custom = self.make_phase("custom", [self.historical], "new different assertion")
        self.finish_pair()
        with self.assertRaisesRegex(ValueError, "assertion details"):
            self.run_gate()

    def test_new_custom_failure_and_required_regression_failure_are_rejected(self):
        for failure in ("AXPositionTest.UnexpectedRegression", self.manifest["testTargets"][0]["requiredTests"][0]):
            with self.subTest(failure=failure):
                self.custom = self.make_phase("custom", [failure])
                self.finish_pair()
                with self.assertRaises(ValueError):
                    self.run_gate()

    def test_missing_required_case_is_rejected_even_when_summary_claims_success(self):
        spec = control.custom_targets(self.manifest)[0]
        path = self.directory / "custom" / f"{spec['target']}.xml"
        root = ET.parse(path)
        for parent in root.iter():
            for case in list(parent):
                if case.tag == "testcase" and f"{case.get('classname')}.{case.get('name')}" == spec["requiredTests"][0]:
                    parent.remove(case)
        root.write(path)
        with self.assertRaisesRegex(ValueError, "did not complete"):
            self.run_gate()

    def test_incomplete_measurement_or_wrong_native_source_is_rejected(self):
        for change in (dict(measurementComplete=False), dict(sourceAfterBuild={"sourceCommit": "f" * 40})):
            with self.subTest(change=change):
                write_json(self.directory / "custom/measurement.json", self.custom | change)
                with self.assertRaises(ValueError):
                    self.run_gate()

    def test_claimed_gn_identity_must_match_the_final_raw_assignment(self):
        path = self.directory / "custom/args.gn"
        with path.open("a") as stream:
            stream.write('engine_version = "' + "f" * 40 + '"\n')
        with self.assertRaisesRegex(ValueError, "GN input"):
            self.run_gate()


class CandidateRuntimeGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.policy = ready_policy()
        self.target, self.manifest = gates.native.load_config()
        self.dll = "d" * 64
        hashes = {"complete": self.dll, "stock": "e" * 64, "appSnapshotSha256": "f" * 64}
        diagnostic = {"architecture": "x64", "sourceCommit": gates.CUSTOM,
                      "diagnosticWorkflowCommit": self.policy["runtime"]["workflowCommit"],
                      "originalBuildRun": f"https://github.com/palmoni5/flutter/actions/runs/{self.policy['engineRunId']}",
                      "archiveSha256": self.policy["architectures"]["x64"]["engineZipSha256"],
                      "integrityVerified": True, "diagnosticOnly": True, "releaseApproval": False,
                      "sourceComposition": {"sourceCommit": gates.CUSTOM, "engineSourceRevision": gates.ENGINE,
                                            "sourceMatchesReviewedQueue": True, "expectedNativeTree": gates.NATIVE_TREE,
                                            "patchSha256": gates.native.patch_hashes(self.manifest)},
                      "nativeTests": {"status": "failed-or-incomplete", "missingSuites": ["flutter_windows_unittests"]}}
        write_json(self.directory / "diagnostic-artifact.json", diagnostic)
        write_json(self.directory / "sha256.json", hashes)
        cases = []
        for index in range(3):
            cases.append(dict(height=12, longestLine=20, minIntrinsicWidth=5, maxIntrinsicWidth=20,
                              lines=[[True, 1, 2, 3, 4, 5, 6]], exceededMaxLines=index == 2,
                              selectionBoxes=[[0, 0, 20, 12, "rtl"]], placeholderBoxes=[[0, 0, 5, 12, "rtl"]]))
        geometry = {"geometry": cases, "scaling": [dict(groups=n, characters=n * 20, letterSpacing=spacing,
                    lineCount=n, layoutMicros=n * 100) for spacing in (0, 0.25) for n in (4000, 8000, 16000)]}
        trials = []
        for round_number in range(1, 4):
            for variant in ("stock", "complete"):
                write_json(self.directory / f"{variant}-{round_number}.json", geometry)
                report = {"schemaVersion": 1, "scenario": "concurrent-raw-image-decode-and-render", "minimumDurationMillis": 25000,
                          "durationMillis": 25200, "workers": 4, "imageWidth": 512, "imageHeight": 512, "passed": True,
                          "renderedFrames": 100, "decodedImagesPerWorker": [40] * 4, "errors": [],
                          "architecture": "x64", "engineRevision": gates.ENGINE, "engineSourceCommit": gates.CUSTOM}
                file = f"image-stress-{variant}-{round_number}.json"
                write_json(self.directory / file, report)
                trials.append(dict(variant=variant, round=round_number, passed=True, exitCode=0, timedOut=False,
                                   reportFile=file, reportValidated=True, report=report))
            write_json(self.directory / f"comparison-{round_number}.json", gates.geometry.compare_reports(geometry, geometry))
        self.stress = dict(customAllPassed=True, stockAllPassed=True, sourceCommit=gates.CUSTOM, releaseApproval=False, trials=trials)
        write_json(self.directory / "image-stress-results.json", self.stress)
        self.report = dict(architecture="x64", nativeHostArchitecture="x64", sourceCommit=gates.CUSTOM,
                           workflowCommit=self.policy["runtime"]["workflowCommit"], frameworkRevision=self.target["frameworkRevision"],
                           engineRevision=gates.ENGINE, diagnosticOnly=True, releaseApproval=False, runsPerEngine=3,
                           geometryComparison="passed", snapshotSha256=hashes["appSnapshotSha256"], imageStress=self.stress)
        write_json(self.directory / "runtime-results.json", self.report)

    def run_gate(self):
        return gates.validate_runtime(self.directory, "x64", self.policy, self.target, self.manifest, self.dll)

    def test_raw_runtime_and_bound_dll_are_required(self):
        self.assertFalse(self.run_gate()["releaseApproval"])
        self.dll = "c" * 64
        with self.assertRaisesRegex(ValueError, "DLL"):
            self.run_gate()

    def test_claimed_geometry_pass_does_not_hide_different_raw_geometry(self):
        path = self.directory / "complete-2.json"
        data = gates.read_json(path)
        data["geometry"][0]["height"] += 1
        write_json(path, data)
        with self.assertRaisesRegex(ValueError, "differs"):
            self.run_gate()

    def test_claimed_stress_pass_does_not_hide_insufficient_decode_work(self):
        trial = next(item for item in self.stress["trials"] if item["variant"] == "complete")
        trial["report"]["decodedImagesPerWorker"] = [1000, 1000, 1000, 1]
        write_json(self.directory / trial["reportFile"], trial["report"])
        write_json(self.directory / "image-stress-results.json", self.stress)
        write_json(self.directory / "runtime-results.json", self.report)
        with self.assertRaisesRegex(ValueError, "decode"):
            self.run_gate()

    def test_failed_or_missing_custom_trial_cannot_be_waived(self):
        self.stress["trials"].pop()
        write_json(self.directory / "image-stress-results.json", self.stress)
        write_json(self.directory / "runtime-results.json", self.report)
        with self.assertRaisesRegex(ValueError, "three"):
            self.run_gate()


class CandidatePolicyTests(unittest.TestCase):
    def test_pending_artifact_identity_cannot_enable_packaging(self):
        policy = ready_policy()
        gates.validate_policy(policy)
        policy["control"]["artifact"] = None
        with self.assertRaisesRegex(ValueError, "immutable"):
            gates.validate_policy(policy)
        policy = ready_policy()
        policy["enabled"] = False
        with self.assertRaisesRegex(ValueError, "disabled"):
            gates.validate_policy(policy)


if __name__ == "__main__":
    unittest.main()
