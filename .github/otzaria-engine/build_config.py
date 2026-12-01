"""Check source identity, patch composition, native tests and packaged engine evidence."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile


ROOT = Path(__file__).resolve().parent
REPOSITORY = "palmoni5/flutter"
BINARIES = {"flutter_windows.dll", "flutter_windows.dll.exp", "flutter_windows.dll.lib", "flutter_windows.dll.pdb"}
REVISION_FIELDS = (
    "frameworkRevision", "engineSourceRevision", "engineRevision", "engineArtifactRevision",
    "engineContentHash", "dartRevision", "skiaRevision", "depotToolsRevision",
)
TEST_BINARIES = {"flutter_windows_unittests.exe", "common_cpp_unittests.exe", "accessibility_unittests.exe"}


def digest(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def json_read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def git(source, *args, env=None):
    return subprocess.check_output(["git", "-C", str(source), *args], env=env, text=True, encoding="utf-8").strip()


def load_config(root=ROOT):
    target = json_read(root / "target.json")
    if target.get("schemaVersion") != 1 or target.get("enabled") is not True:
        raise ValueError("The target is not enabled; verify the official SDK revisions before building.")
    if target.get("repository") != REPOSITORY or target.get("variant") != "complete" or target.get("releaseIntent") != "test-only":
        raise ValueError("Only the complete engine in palmoni5/flutter is supported.")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", target.get("flutterVersion", "")):
        raise ValueError("flutterVersion must identify an exact stable SDK.")
    for field in REVISION_FIELDS:
        if not re.fullmatch(r"[a-f0-9]{40}", target.get(field) or ""):
            raise ValueError(f"{field} must be a verified full revision, not a branch, placeholder or short hash.")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.", target.get("visualCppVersionPrefix", "")):
        raise ValueError("The Visual C++ version prefix is invalid.")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", target.get("windowsSdkVersion", "")):
        raise ValueError("The Windows SDK version is invalid.")

    manifest = json_read(root / "native-patches.json")
    if manifest.get("schemaVersion") != 1 or manifest.get("buildMode") != "baked-native-source" or manifest.get("releaseIntent") != "test-only":
        raise ValueError("Unsupported native patch manifest schema.")
    base = manifest.get("sourceBase", {})
    if base.get("status") != "verified":
        raise ValueError("The patch queue is still provisional for this source base.")
    for field in ("flutterVersion", "frameworkRevision", "engineSourceRevision", "skiaRevision"):
        if base.get(field) != target[field]:
            raise ValueError(f"Patch queue sourceBase.{field} does not match the selected SDK.")
    seen = set()
    for component in ("flutter", "skia"):
        patches = manifest.get(component)
        if not isinstance(patches, list) or not patches:
            raise ValueError(f"The {component} patch queue is empty.")
        for patch in patches:
            file = patch.get("file", "")
            path = PurePosixPath(file)
            if not file.startswith(f"patches/{component}/") or path.suffix != ".patch" or ".." in path.parts or "\\" in file:
                raise ValueError(f"Invalid patch path: {file}")
            if file in seen:
                raise ValueError(f"Repeated patch: {file}")
            seen.add(file)
            if not re.fullmatch(r"[a-f0-9]{64}", patch.get("sha256", "")) or digest(root / file) != patch["sha256"]:
                raise ValueError(f"Patch hash differs: {file}")
    tracked_patches = {p.relative_to(root).as_posix() for p in (root / "patches").rglob("*.patch")}
    if tracked_patches != seen:
        raise ValueError("Every checked-in patch must occur exactly once in the manifest.")
    specs = manifest.get("testTargets", [])
    if len(specs) != 3 or {spec.get("binary") for spec in specs} != TEST_BINARIES:
        raise ValueError("All three native test binaries are required.")
    required = {test for patch in manifest["flutter"] for test in patch.get("requiredTests", [])}
    listed = {test for spec in specs for test in spec.get("requiredTests", [])}
    if not required or required != listed:
        raise ValueError("The test targets must cover every patch regression test.")
    for spec in specs:
        if not re.fullmatch(r"[A-Za-z0-9_.*:]+", spec.get("filter", "")):
            raise ValueError("Native test filters must be positive suite patterns.")
        if not spec.get("requiredTests"):
            raise ValueError("Each native binary must have required regression tests.")
    return target, manifest


def patch_hashes(manifest):
    return {patch["file"]: patch["sha256"] for component in ("flutter", "skia") for patch in manifest[component]}


def check_source(source, target, manifest, workflow_sha, root=ROOT):
    if git(source, "rev-parse", "HEAD") != workflow_sha:
        raise ValueError("The source checkout differs from the workflow commit.")
    if git(source, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("The source checkout has tracked modifications before dependency synchronization.")
    base = target["engineSourceRevision"]
    with tempfile.TemporaryDirectory(prefix="otzaria-source-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        git(source, "read-tree", base, env=env)
        for patch in manifest["flutter"]:
            git(source, "apply", "--cached", "--whitespace=error", str(root / patch["file"]), env=env)
        expected_tree = git(source, "write-tree", env=env)
    exclusions = (
        ":(exclude).github/otzaria-engine/**",
        ":(exclude).github/workflows/otzaria-engine-build.yml",
    )
    unexpected = git(source, "diff", "--name-only", expected_tree, workflow_sha, "--", ".", *exclusions)
    if unexpected:
        raise ValueError(f"Source differs from the official engine plus the reviewed native queue:\n{unexpected}")
    deps = git(source, "show", f"{base}:DEPS")
    for key, field in (("skia_revision", "skiaRevision"), ("dart_revision", "dartRevision")):
        match = re.search(rf"['\"]{key}['\"]\s*:\s*['\"]([a-f0-9]{{40}})['\"]", deps)
        if not match or match.group(1) != target[field]:
            raise ValueError(f"The official engine DEPS do not match {field}.")
    sdk_pin = git(source, "show", f"{target['frameworkRevision']}:bin/internal/engine.version")
    if sdk_pin.strip() != target["engineArtifactRevision"]:
        raise ValueError("The official SDK does not pin the requested engine artifact revision.")
    return {
        "sourceCommit": workflow_sha,
        "engineSourceRevision": base,
        "expectedNativeTree": expected_tree,
        "patchSha256": patch_hashes(manifest),
        "sourceMatchesReviewedQueue": True,
    }


def check_gtest(xml_path, required_tests):
    tree = ET.parse(xml_path).getroot()
    cases = list(tree.iter("testcase"))
    if not cases or tree.findall(".//failure") or tree.findall(".//error"):
        raise ValueError(f"Native tests failed or produced no results: {xml_path}")
    completed = [case for case in cases if case.get("status") == "run" and case.get("result") == "completed"]
    executed = {f"{case.get('classname')}.{case.get('name')}" for case in completed}
    missing = set(required_tests) - executed
    if missing:
        raise ValueError(f"Required regression tests did not execute: {sorted(missing)}")
    return {"tests": len(cases), "completed": len(completed), "requiredTests": list(required_tests)}


def check_tests(directory, manifest):
    return {Path(spec["binary"]).stem: check_gtest(directory / f"{Path(spec['binary']).stem}.xml", spec["requiredTests"])
            for spec in manifest["testTargets"]}


def check_artifact_integrity(directory, arch, target, manifest, workflow_sha):
    if arch not in ("x64", "arm64"):
        raise ValueError("Unsupported architecture.")
    release = directory / "complete"
    provenance = json_read(release / "provenance.json")
    expected = {
        "variant": "complete", "architecture": arch, "runtimeMode": "release",
        "sourceRepository": f"https://github.com/{REPOSITORY}",
        "sourceCommit": workflow_sha, "workflowCommit": workflow_sha,
        "officialFrameworkRevision": target["frameworkRevision"],
        "officialEngineSourceRevision": target["engineSourceRevision"],
        "compatibilityEngineVersion": target["engineRevision"],
        "engineArtifactRevision": target["engineArtifactRevision"],
        "officialEngineContentHash": target["engineContentHash"],
        "skiaCommit": target["skiaRevision"], "dartCommit": target["dartRevision"],
        "flutterVersion": target["flutterVersion"], "patchSha256": patch_hashes(manifest),
    }
    for key, value in expected.items():
        if provenance.get(key) != value:
            raise ValueError(f"Unexpected provenance field: {key}")
    compiled_hash = provenance.get("compiledEngineContentHash", "")
    args_gn = (directory / "args.gn").read_text(encoding="utf-8-sig")
    match = re.search(r'(?m)^content_hash\s*=\s*"([a-f0-9]{40})"\s*$', args_gn)
    if not match or not re.fullmatch(r"[a-f0-9]{40}", compiled_hash) or match.group(1) != compiled_hash:
        raise ValueError("The custom compiled content hash differs from args.gn.")
    source_report = json_read(directory / "source-composition.json")
    if source_report.get("sourceMatchesReviewedQueue") is not True or source_report.get("sourceCommit") != workflow_sha:
        raise ValueError("The source composition evidence is missing or mismatched.")
    if source_report.get("patchSha256") != patch_hashes(manifest):
        raise ValueError("The source composition describes a different patch queue.")
    exports = (directory / "baseline-exports.txt").read_text(encoding="utf-8-sig")
    if not exports.strip() or exports != (directory / "complete-exports.txt").read_text(encoding="utf-8-sig"):
        raise ValueError("The official and custom DLL export tables differ.")
    checksums = {}
    for line in (release / "SHA256SUMS.txt").read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  ([^/\\]+)", line)
        if not match or match.group(2) in checksums:
            raise ValueError("Invalid or repeated archive checksum entry.")
        checksums[match.group(2)] = match.group(1)
    archive_name = f"flutter_windows-windows-{arch}-release.zip"
    if set(checksums) != BINARIES | {archive_name} or digest(release / archive_name) != checksums[archive_name]:
        raise ValueError("The archive or checksum manifest does not match.")
    with zipfile.ZipFile(release / archive_name) as archive:
        if set(archive.namelist()) != BINARIES or len(archive.infolist()) != len(BINARIES):
            raise ValueError("The archive must contain precisely the DLL and its three matching symbols/import files.")
        for name in BINARIES:
            data = archive.read(name)
            if not data or hashlib.sha256(data).hexdigest() != checksums[name]:
                raise ValueError(f"Invalid binary checksum: {name}")
    return {"architecture": arch, "archiveSha256": checksums[archive_name], "integrityVerified": True}


def check_artifact(directory, arch, target, manifest, workflow_sha):
    # Keep the existing artifact gate unchanged. Diagnostics use the integrity
    # check above, but cannot turn failed or missing native tests into approval.
    integrity = check_artifact_integrity(directory, arch, target, manifest, workflow_sha)
    if arch == "x64":
        provenance = json_read(directory / "complete/provenance.json")
        if provenance.get("nativeUnitTests") != "passed; see native-test-results.json":
            raise ValueError("Native tests are not complete for the x64 artifact.")
        tests = check_tests(directory, manifest)
        if json_read(directory / "native-test-results.json") != tests:
            raise ValueError("The native test summary differs from its XML evidence.")
    return {"architecture": arch, "archiveSha256": integrity["archiveSha256"], "verified": True}


def describe_native_tests(directory, manifest):
    suites = {}
    missing_suites = []
    failed_tests = []
    missing_tests = []
    for spec in manifest["testTargets"]:
        suite = Path(spec["binary"]).stem
        xml_path = directory / f"{suite}.xml"
        result = {"xml": xml_path.name, "requiredTests": spec["requiredTests"]}
        suites[suite] = result
        if not xml_path.is_file():
            missing_suites.append(suite)
            missing_tests.extend(spec["requiredTests"])
            result.update(status="missing", missingRequiredTests=spec["requiredTests"])
            continue
        try:
            tree = ET.parse(xml_path).getroot()
        except (OSError, ET.ParseError) as error:
            missing_tests.extend(spec["requiredTests"])
            result.update(status="invalid", error=str(error), missingRequiredTests=spec["requiredTests"])
            continue
        cases = list(tree.iter("testcase"))
        completed = [case for case in cases if case.get("status") == "run" and case.get("result") == "completed"]
        executed = {f"{case.get('classname')}.{case.get('name')}" for case in completed}
        failures = []
        for case in cases:
            for error in [*case.findall("failure"), *case.findall("error")]:
                failure = {
                    "test": f"{case.get('classname')}.{case.get('name')}",
                    "suite": suite, "message": error.get("message") or (error.text or "").strip(),
                }
                failures.append(failure)
                failed_tests.append(failure)
        missing = sorted(set(spec["requiredTests"]) - executed)
        missing_tests.extend(missing)
        result.update(
            status="passed" if cases and not failures and not missing and not tree.findall(".//error") and not tree.findall(".//failure") else "failed-or-incomplete",
            tests=len(cases), executed=sum(case.get("status") == "run" for case in cases), completed=len(completed),
            skipped=sum(case.get("result") == "skipped" for case in cases),
            disabled=sum(case.get("result") == "suppressed" for case in cases),
            passed=sum(not case.findall("failure") and not case.findall("error") for case in completed),
            failures=failures, missingRequiredTests=missing,
        )
    passed = bool(suites) and all(suite["status"] == "passed" for suite in suites.values())
    return {
        "status": "passed" if passed else "failed-or-incomplete",
        "allRequiredSuitesPassed": passed, "missingSuites": missing_suites,
        "failedTests": failed_tests, "missingRequiredTests": sorted(set(missing_tests)), "suites": suites,
    }


def diagnose_artifact(directory, arch, target, manifest, build_sha, source, build_run_id, root=ROOT):
    if not re.fullmatch(r"[a-f0-9]{40}", build_sha or ""):
        raise ValueError("Diagnostics require the full original engine build SHA.")
    if not isinstance(build_run_id, int) or build_run_id <= 0:
        raise ValueError("Diagnostics require the exact original engine build run ID.")
    integrity = check_artifact_integrity(directory, arch, target, manifest, build_sha)
    source_result = check_source(source, target, manifest, build_sha, root)
    recorded_source = json_read(directory / "source-composition.json")
    for key in ("engineSourceRevision", "expectedNativeTree", "sourceCommit", "patchSha256"):
        if recorded_source.get(key) != source_result[key]:
            raise ValueError(f"Artifact source composition differs from the independently replayed source: {key}")
    provenance = json_read(directory / "complete/provenance.json")
    build_run = f"https://github.com/{REPOSITORY}/actions/runs/{build_run_id}"
    if provenance.get("workflowRun") != build_run or provenance.get("releaseIntent") != "test-only":
        raise ValueError("The artifact is not from the requested original test build run.")
    native = describe_native_tests(directory, manifest)
    native["provenanceStatus"] = provenance.get("nativeUnitTests", "missing")
    return {
        **integrity, "diagnosticOnly": True, "releaseApproval": False,
        "sourceCommit": build_sha, "originalBuildRun": build_run,
        "diagnosticWorkflowCommit": os.environ.get("GITHUB_SHA"),
        "sourceComposition": source_result, "nativeTests": native,
        "policy": "Integrity permits diagnostic runtime measurements only. Native failures and missing suites remain unresolved; the regular verify-artifact gate is unchanged. No release approval is granted.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "verify-source", "verify-tests", "verify-artifact", "diagnostic"))
    parser.add_argument("path", nargs="?", type=Path)
    parser.add_argument("arch", nargs="?", choices=("x64", "arm64"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--build-sha")
    parser.add_argument("--build-run-id", type=int)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    try:
        target, manifest = load_config()
        if args.command == "validate":
            result = {"flutterVersion": target["flutterVersion"], "engineSourceRevision": target["engineSourceRevision"], "patches": len(patch_hashes(manifest))}
        elif args.command == "verify-source":
            result = check_source(args.path, target, manifest, os.environ["GITHUB_SHA"])
        elif args.command == "verify-tests":
            result = check_tests(args.path, manifest)
        elif args.command == "diagnostic":
            if args.path is None or args.arch is None or args.source is None:
                raise ValueError("Diagnostics require artifact path, architecture and --source checkout.")
            result = diagnose_artifact(args.path, args.arch, target, manifest, args.build_sha, args.source, args.build_run_id)
        else:
            result = check_artifact(args.path, args.arch, target, manifest, os.environ["GITHUB_SHA"])
        encoded = json.dumps(result, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded, encoding="utf-8")
        print(encoded, end="")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, ET.ParseError, zipfile.BadZipFile) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
