"""Gates for a combined SDK test candidate, separate from engine release approval."""

import hashlib
import importlib.util
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent
ENGINE_INFRA = ROOT.parent / "otzaria-engine"
FRAMEWORK = "2289e3eb80a5dfcbaa0ee47b55e5d7cb22053626"
ENGINE = "4d35714800b9266b6693a58e1225ecd7e9e45ed7"
CUSTOM = "eebeb072a742554c4ebce4ae09158455578afa7b"
NATIVE_TREE = "e21fbee5bea32f7d795af57a2369d44efa52d86f"
COMPILED_CONTENT = "ecb4256ac52e7073bbf8d0ee0819c9973c73d72c"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load_module("candidate_native_config", ENGINE_INFRA / "build_config.py")
image_stress = load_module("candidate_image_stress", ENGINE_INFRA / "probes/run_image_stress.py")
geometry = load_module("candidate_geometry", ENGINE_INFRA / "probes/compare_paragraph_style_lookup.py")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def object_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def validate_policy(policy):
    require(policy.get("schemaVersion") == 1 and policy.get("enabled") is True,
            "Candidate packaging is disabled until the completed evidence and failure review are pinned")
    require(policy.get("repository") == "palmoni5/flutter" and policy.get("purpose") == "combined-sdk-test-candidate"
            and policy.get("releaseApproval") is False, "Only an unapproved test candidate may be assembled")
    require(policy.get("frameworkRevision") == FRAMEWORK and policy.get("compatibilityEngineVersion") == ENGINE
            and policy.get("customEngineSourceCommit") == CUSTOM, "The framework, engine compatibility or native source pin differs")
    require(policy.get("sdkRunId") == 46756710289 and policy.get("engineRunId") == 46742979921,
            "Use the exact completed SDK and native build runs")
    for kind in ("runtime", "control"):
        spec = policy.get(kind, {})
        require(type(spec.get("runId")) is int and spec["runId"] > 0
                and re.fullmatch(r"[a-f0-9]{40}", spec.get("workflowCommit", "")), "Completed measurement runs need exact identities")
    require(policy["control"].get("jobName") == "Measure baseline then custom x64 (no release gate)", "Unexpected control job")
    records = [policy["control"].get("artifact")]
    require(set(policy.get("architectures", {})) == {"x64", "arm64"}, "Both Windows SDK architectures must be pinned")
    for arch, spec in policy["architectures"].items():
        records.extend((spec.get("sdkArtifact"), spec.get("engineArtifact"), policy["runtime"].get("artifacts", {}).get(arch)))
        for key in ("sdkZipSha256", "engineZipSha256"):
            require(re.fullmatch(r"[a-f0-9]{64}", spec.get(key, "")), "Both inner ZIP hashes must be pinned")
    for record in records:
        require(isinstance(record, dict) and type(record.get("id")) is int and record["id"] > 0
                and isinstance(record.get("name"), str) and record["name"]
                and re.fullmatch(r"[a-f0-9]{64}", record.get("sha256", "")), "Every input artifact needs its immutable ID, name and actual outer digest")
    reviewed = policy.get("reviewedBaselineFailures")
    require(isinstance(reviewed, list), "Failure review must be explicit")
    seen = set()
    for review in reviewed:
        require(isinstance(review, dict) and isinstance(review.get("test"), str) and review["test"] not in seen
                and isinstance(review.get("assessment"), str) and review["assessment"].strip()
                and all(re.fullmatch(r"[a-f0-9]{64}", review.get(key, "")) for key in ("baselineSignature", "customSignature")),
                "A reviewed baseline failure needs both exact assertion signatures and an assessment")
        seen.add(review["test"])
    return policy


def validate_receipt(receipt, artifact, run_id, source):
    require(receipt.get("repository") == "palmoni5/flutter" and receipt.get("artifactId") == artifact["id"]
            and receipt.get("artifactName") == artifact["name"] and receipt.get("originalRunId") == run_id
            and receipt.get("sourceCommit") == source and receipt.get("apiDigest") == f"sha256:{artifact['sha256']}"
            and receipt.get("downloadedZip", {}).get("sha256") == artifact["sha256"]
            and receipt.get("digestVerifiedBeforeExtraction") is True,
            "The input artifact was not verified against its pinned source, run and ZIP bytes")


def validate_source_proof(proof, target, manifest, phase):
    require(proof.get("sourceCommit") == (ENGINE if phase == "baseline" else CUSTOM), "The measured native source differs")
    if phase == "baseline":
        require(proof.get("trackedSourceClean") is True and proof.get("patchesApplied") == []
                and proof.get("dependenciesVerified") is True
                and proof.get("dependencies") == {name: target[name + "Revision"] for name in ("dart", "skia")},
                "Baseline source or dependencies were modified")
    else:
        require(proof.get("sourceMatchesReviewedQueue") is True and proof.get("engineSourceRevision") == ENGINE
                and proof.get("expectedNativeTree") == NATIVE_TREE and proof.get("patchSha256") == native.patch_hashes(manifest),
                "Custom source does not match the complete reviewed native patch queue")
        require(proof.get("dartRevision") == target["dartRevision"] and proof.get("skiaRevision") == target["skiaRevision"]
                and proof.get("skiaPatchedFiles") == {entry["path"]: entry["patchedSha256"] for entry in manifest["files"]["skia"]},
                "Custom Dart or external Skia source differs")


def failure_signatures(report):
    grouped = {}
    for suite in report["suites"]:
        for failure in suite["failures"]:
            grouped.setdefault(failure["test"], []).append({"suite": suite["target"], **failure})
    return {name: object_digest(sorted(records, key=lambda entry: json.dumps(entry, sort_keys=True)))
            for name, records in grouped.items()}


def validate_control(directory, policy, target, manifest, control_module):
    baseline = read_json(directory / "baseline/measurement.json")
    custom = read_json(directory / "custom/measurement.json")
    expected_run = f"https://github.com/palmoni5/flutter/actions/runs/{policy['control']['runId']}"
    for phase, report in (("baseline", baseline), ("custom", custom)):
        require(report.get("schemaVersion") == 1 and report.get("phase") == phase
                and report.get("measurementComplete") is True and report.get("releaseApproval") is False
                and report.get("workflowCommit") == policy["control"]["workflowCommit"] and report.get("workflowRun") == expected_run,
                "The baseline/custom measurement is incomplete or belongs to another run")
        measured_target = report.get("target", {})
        for key in (*native.REVISION_FIELDS, "flutterVersion", "visualCppVersionPrefix", "windowsSdkVersion"):
            require(measured_target.get(key) == target[key], "The paired measurement used different build inputs")
        require(measured_target.get("comparedCustomBuildCommit") == CUSTOM
                and measured_target.get("comparedCustomContentHash") == COMPILED_CONTENT,
                "The control compared a different custom engine")
        for when in ("sourceBeforeBuild", "sourceAfterBuild"):
            validate_source_proof(report.get(when, {}), target, manifest, phase)
        expected_gn = {
            "engine_version": ENGINE, "content_hash": target["engineContentHash"] if phase == "baseline" else COMPILED_CONTENT,
            "dart_version": target["dartRevision"], "skia_version": target["skiaRevision"],
            "dart_sdk_verification_hash": target["dartRevision"][:10], "target_cpu": "x64", "flutter_runtime_mode": "release",
        }
        observed_gn = control_module.check_gn(directory / phase / "args.gn", measured_target, phase)
        require(report.get("gnIdentity") == expected_gn == observed_gn, "The native measurement used different GN identities")
        specs = control_module.TEST_TARGETS if phase == "baseline" else control_module.custom_targets(manifest)
        suites = report.get("suites", [])
        require(len(suites) == len(specs) and {suite.get("target") for suite in suites} == {spec["target"] for spec in specs},
                "All three paired native suites must be present")
        for spec in specs:
            suite = next(item for item in suites if item["target"] == spec["target"])
            require(suite.get("buildExitCode") == 0 and suite.get("filter") == spec["filter"], "A suite build failed or its filter changed")
            observed = control_module.inspect_gtest(directory / phase / f"{spec['target']}.xml", suite.get("testExitCode"), spec)
            require(all(suite.get(key) == value for key, value in observed.items()), "Native measurement summary differs from its XML")
        failures = sorted({failure["test"] for suite in suites for failure in suite["failures"]})
        require(report.get("failureNames") == failures
                and report.get("allTestsPassed") == all(suite["allTestsPassed"] for suite in suites)
                and report.get("requiredTestsPassed") == all(suite["requiredTestsPassed"] for suite in suites),
                "The paired measurement aggregate differs from its full suite results")
    require(custom["requiredTestsPassed"] is True, "A required custom regression test failed or did not execute")
    for field in ("runnerImage", "visualCppVersion", "windowsSdkVersion"):
        require(baseline.get(field) and baseline[field] == custom.get(field), "Baseline and custom were not measured in the same recorded environment")
    comparison = read_json(directory / "comparison.json")
    expected_comparison = {
        "measurementComplete": True, "baselineAllTestsPassed": baseline["allTestsPassed"],
        "customAllTestsPassed": custom["allTestsPassed"], "customRequiredTestsPassed": True,
        "baselineFailureNames": baseline["failureNames"], "customFailureNames": custom["failureNames"],
        "overlappingFailureNames": sorted(set(baseline["failureNames"]) & set(custom["failureNames"])),
        "failureOriginAssessment": "not determined automatically; compare full assertion details and XML, not only names",
        "releaseApproval": False,
    }
    require(comparison == expected_comparison, "The comparison differs from the two complete measurements")
    transition = read_json(directory / "custom/source-transition.json")
    require(transition.get("complete") is True and transition.get("releaseApproval") is False, "The exact source transition did not complete")
    validate_source_proof(transition.get("baselineSource", {}), target, manifest, "baseline")
    validate_source_proof(transition.get("customSource", {}), target, manifest, "custom")
    before, after = failure_signatures(baseline), failure_signatures(custom)
    reviews = {entry["test"]: entry for entry in policy["reviewedBaselineFailures"]}
    require(set(reviews) == set(after), "A new/unreviewed custom failure exists, or the failure review no longer matches")
    for name, signature in after.items():
        review = reviews[name]
        require(name in before and review["baselineSignature"] == before[name] and review["customSignature"] == signature,
                "A failure changed or was not reviewed against the exact baseline assertion details")
    return {
        "measurementComplete": True, "architecture": "x64", "allNativeTestsPassed": custom["allTestsPassed"],
        "requiredCustomTestsPassed": True, "customFailureNames": custom["failureNames"],
        "baselineFailureNames": baseline["failureNames"], "baselineFailureSignatures": before, "customFailureSignatures": after,
        "reviewedBaselineFailures": policy["reviewedBaselineFailures"], "releaseApproval": False,
        "scope": "Complete paired x64 native measurement; it does not constitute ARM64 native unit-test execution or release approval.",
    }


def validate_runtime(directory, arch, policy, target, manifest, engine_dll_sha256):
    diagnostic = read_json(directory / "diagnostic-artifact.json")
    require(diagnostic.get("architecture") == arch and diagnostic.get("sourceCommit") == CUSTOM
            and diagnostic.get("diagnosticWorkflowCommit") == policy["runtime"]["workflowCommit"]
            and diagnostic.get("originalBuildRun") == f"https://github.com/palmoni5/flutter/actions/runs/{policy['engineRunId']}"
            and diagnostic.get("archiveSha256") == policy["architectures"][arch]["engineZipSha256"]
            and diagnostic.get("integrityVerified") is True and diagnostic.get("diagnosticOnly") is True
            and diagnostic.get("releaseApproval") is False,
            "Runtime diagnostic did not verify the requested native artifact")
    source = diagnostic.get("sourceComposition", {})
    require(source.get("sourceCommit") == CUSTOM and source.get("engineSourceRevision") == ENGINE
            and source.get("sourceMatchesReviewedQueue") is True and source.get("expectedNativeTree") == NATIVE_TREE
            and source.get("patchSha256") == native.patch_hashes(manifest), "Runtime source replay differs from the complete native stack")
    report = read_json(directory / "runtime-results.json")
    expected = {
        "architecture": arch, "nativeHostArchitecture": arch, "sourceCommit": CUSTOM,
        "workflowCommit": policy["runtime"]["workflowCommit"], "frameworkRevision": target["frameworkRevision"],
        "engineRevision": ENGINE, "diagnosticOnly": True, "releaseApproval": False,
        "runsPerEngine": 3, "geometryComparison": "passed",
    }
    require(all(report.get(key) == value for key, value in expected.items()), "The native runtime did not complete on the pinned native host and official AOT source")
    hashes = read_json(directory / "sha256.json")
    require(hashes.get("complete") == engine_dll_sha256 and hashes.get("appSnapshotSha256") == report.get("snapshotSha256")
            and re.fullmatch(r"[a-f0-9]{64}", hashes.get("appSnapshotSha256", "")), "Runtime used different custom DLL or AOT bytes")
    measurements = []
    for round_number in range(1, 4):
        measured = geometry.compare_reports(read_json(directory / f"stock-{round_number}.json"), read_json(directory / f"complete-{round_number}.json"))
        require(measured == read_json(directory / f"comparison-{round_number}.json"), "Stored paragraph comparison differs from its raw reports")
        measurements.append(measured)
    stress = read_json(directory / "image-stress-results.json")
    require(stress == report.get("imageStress") and stress.get("customAllPassed") is True
            and stress.get("releaseApproval") is False and stress.get("sourceCommit") == CUSTOM,
            "Custom image stress was not completed successfully")
    trials = stress.get("trials", [])
    require(len(trials) == 6 and {(trial.get("variant"), trial.get("round")) for trial in trials}
            == {(variant, round_number) for variant in ("stock", "complete") for round_number in (1, 2, 3)},
            "All three stock and custom image trials must be recorded")
    for trial in trials:
        if trial["variant"] != "complete":
            continue
        expected_file = f"image-stress-complete-{trial['round']}.json"
        require(trial.get("passed") is True and trial.get("exitCode") == 0 and trial.get("timedOut") is False
                and trial.get("reportFile") == expected_file and trial.get("reportValidated") is True,
                "A custom image trial failed, timed out or was replaced")
        measured = read_json(directory / expected_file)
        require(measured == trial.get("report"), "Image stress summary differs from its measured report")
        image_stress.validate_report(measured, architecture=arch, engine_revision=ENGINE, build_sha=CUSTOM)
    return {"architecture": arch, "sourceCommit": CUSTOM, "sameOfficialAotSnapshotSha256": report["snapshotSha256"],
            "geometryComparisons": measurements, "imageStress": stress, "dllSha256": hashes,
            "originalNativeTestStatus": diagnostic["nativeTests"], "releaseApproval": False}
