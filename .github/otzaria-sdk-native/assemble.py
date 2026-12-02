"""Assemble a release-engine SDK test candidate from completed, pinned artifacts.

This command does not build Flutter's native engine or approve a release. It
requires completed diagnostic jobs plus reviewed paired native-test evidence.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import gates
import overlay


ROOT = Path(__file__).resolve().parent
downloader = gates.load_module("candidate_download", gates.ENGINE_INFRA / "download_artifact.py")
sdk_evidence = gates.load_module("candidate_sdk_evidence", gates.ENGINE_INFRA / "extract_sdk_evidence.py")
OMITTED_FIXTURE = "engine/src/flutter/flutter_frontend_server/test/fixtures/.dart_tool/package_config.json"
OMITTED_FIXTURE_BLOB = "f3ad2e285852e359f8d5ea42f07b2a4f38480565"
OMITTED_FIXTURE_BYTES = 224


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, encoding="utf-8").strip()


def api_json(path):
    token = os.environ.get("GH_TOKEN")
    gates.require(bool(token), "The Actions read token is required")
    opener = urllib.request.build_opener(downloader.ReadOnlyHttpsRedirect())
    request = urllib.request.Request(f"https://api.github.com/repos/palmoni5/flutter/{path}", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "Otzaria-SDK-test-candidate",
    })
    try:
        with opener.open(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise ValueError(f"Read-only job verification returned HTTP {error.code}; URL and credentials omitted") from None
    except urllib.error.URLError:
        raise ValueError("Read-only job verification failed; URL and credentials omitted") from None


def require_completed_job(spec, job_name):
    run = api_json(f"actions/runs/{spec['runId']}")
    gates.require(run.get("id") == spec["runId"] and run.get("head_sha") == spec["workflowCommit"]
                  and run.get("status") == "completed", "The pinned measurement run has not completed")
    jobs = api_json(f"actions/runs/{spec['runId']}/jobs?per_page=100")
    gates.require(jobs.get("total_count", 101) <= 100, "Unexpected job pagination; inspect the measurement run")
    matching = [job for job in jobs.get("jobs", []) if job.get("name") == job_name]
    gates.require(len(matching) == 1 and matching[0].get("status") == "completed"
                  and matching[0].get("conclusion") == "success", "The required diagnostic/control job did not finish successfully")
    return {"runId": spec["runId"], "workflowCommit": spec["workflowCommit"], "jobId": matching[0]["id"],
            "jobName": job_name, "status": "completed", "conclusion": "success"}


def artifact_inputs(policy, arch):
    selected = policy["architectures"][arch]
    return {
        "runtime": (policy["runtime"]["artifacts"][arch], policy["runtime"]["runId"], policy["runtime"]["workflowCommit"]),
        "control": (policy["control"]["artifact"], policy["control"]["runId"], policy["control"]["workflowCommit"]),
        "engine": (selected["engineArtifact"], policy["engineRunId"], gates.CUSTOM),
        "sdk": (selected["sdkArtifact"], policy["sdkRunId"], gates.FRAMEWORK),
    }


def download_inputs(policy, arch, inputs, evidence):
    # Fail before downloading the SDK if measurements are still running.
    completed = {
        "runtime": require_completed_job(policy["runtime"], f"Diagnostic runtime ({arch})"),
        "control": require_completed_job(policy["control"], policy["control"]["jobName"]),
    }
    write_json(evidence / "completed-job-gates.json", completed)
    receipts = {}
    for kind, (record, run_id, source) in artifact_inputs(policy, arch).items():
        print(f"Verifying and downloading pinned {kind} artifact {record['id']}", flush=True)
        receipt_file = inputs / "sdk-evidence/download-identity.json" if kind == "sdk" else inputs / f"{kind}-download.json"
        receipts[kind] = downloader.download(
            artifact_id=record["id"], name=record["name"], run_id=run_id,
            source_sha=source, digest=record["sha256"], destination=inputs / kind,
            evidence=receipt_file,
        )
        gates.validate_receipt(receipts[kind], record, run_id, source)
    write_json(evidence / "input-artifacts.json", receipts)
    return receipts


def engine_hashes(directory):
    result = {}
    for line in (directory / "complete/SHA256SUMS.txt").read_text(encoding="utf-8-sig").splitlines():
        digest, name = line.split("  ", 1)
        if name in gates.native.BINARIES:
            result[name] = digest
    gates.require(set(result) == gates.native.BINARIES, "The complete four-file engine hash manifest is required")
    return result


def check_inputs(policy, arch, inputs, evidence, control_source, receipts):
    gates.require(git(control_source, "rev-parse", "HEAD") == policy["control"]["workflowCommit"]
                  and not git(control_source, "status", "--porcelain", "--untracked-files=no"),
                  "The control verifier must be checked out cleanly at its pinned source commit")
    control = gates.load_module("candidate_paired_control", control_source / ".github/otzaria-engine-control/control.py")
    target, manifest = gates.native.load_config()
    native_integrity = gates.native.check_artifact_integrity(inputs / "engine", arch, target, manifest, gates.CUSTOM)
    selected = policy["architectures"][arch]
    gates.require(native_integrity["archiveSha256"] == selected["engineZipSha256"], "The native inner archive differs")
    binaries = engine_hashes(inputs / "engine")
    native_status = gates.validate_control(inputs / "control", policy, target, manifest, control)
    runtime = gates.validate_runtime(inputs / "runtime", arch, policy, target, manifest, binaries["flutter_windows.dll"])
    sdk = sdk_evidence.extract(inputs / "sdk", arch, gates.FRAMEWORK, inputs / "sdk-evidence")
    gates.require(sdk["archive"]["sha256"] == selected["sdkZipSha256"], "The SDK inner archive differs from the independently verified pin")
    archive = inputs / "sdk" / sdk["archive"]["file"]
    with zipfile.ZipFile(archive) as package:
        with package.open(f"flutter/bin/cache/artifacts/engine/windows-{arch}-release/flutter_windows.dll") as stream:
            stock_dll = hashlib.file_digest(stream, "sha256").hexdigest()
    gates.require(stock_dll == runtime["dllSha256"]["stock"], "The measured stock runtime DLL differs from the source SDK archive")
    report = {
        "schemaVersion": 1, "architecture": arch, "purpose": "combined-sdk-test-candidate",
        "candidateTestGatePassed": True, "releaseApproval": False,
        "frameworkRevision": gates.FRAMEWORK, "compatibilityEngineVersion": gates.ENGINE,
        "customEngineSourceCommit": gates.CUSTOM, "customCompiledEngineContentHash": gates.COMPILED_CONTENT,
        "policySha256": gates.object_digest(policy), "inputArtifacts": receipts,
        "sdk": sdk, "runtime": runtime, "nativeTestStatus": native_status,
        "originalNativeArtifactStatus": runtime["originalNativeTestStatus"],
        "nativeModeScope": {"windowsRelease": "custom", "windowsDebug": "official", "windowsProfile": "official", "flutterTester": "official"},
        "originalReleaseGate": "unchanged; this candidate gate neither marks all native tests passed nor approves a release",
    }
    gate_path = evidence / "candidate-gate.json"
    write_json(gate_path, report)
    for name in ("comparison.json", "baseline/measurement.json", "custom/measurement.json"):
        target_name = name.replace("/", "-")
        shutil.copyfile(inputs / "control" / name, evidence / f"control-{target_name}")
    shutil.copyfile(inputs / "engine/complete/provenance.json", evidence / "original-engine-provenance.json")
    shutil.copyfile(inputs / "runtime/diagnostic-artifact.json", evidence / "original-native-test-status.json")
    for file in (inputs / "sdk-evidence").iterdir():
        shutil.copyfile(file, evidence / f"base-sdk-{file.name}")
    return archive, binaries, report, gates.native.digest(gate_path)


def run_logged(command, cwd, log, *, timeout=1200):
    print(f"Running {Path(command[0]).name} {' '.join(map(str, command[1:]))}", flush=True)
    try:
        child_env = {key: value for key, value in os.environ.items() if key not in ("GH_TOKEN", "GITHUB_TOKEN")}
        result = subprocess.run([str(part) for part in command], cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout, check=False,
                                env={**child_env, "CI": "true", "FLUTTER_SUPPRESS_ANALYTICS": "true"})
    except subprocess.TimeoutExpired as error:
        log.write_bytes(error.stdout or b"")
        raise ValueError("SDK relocation/build/runtime smoke timed out; see its log") from None
    log.write_bytes(result.stdout)
    sys.stdout.buffer.write(result.stdout)
    sys.stdout.buffer.flush()
    gates.require(result.returncode == 0, f"SDK relocation/build/runtime smoke failed with exit {result.returncode}; see {log.name}")
    return result.stdout


def smoke(sdk, arch, work, evidence, expected_dll):
    flutter = (sdk / "bin/flutter.bat").resolve()
    version_bytes = run_logged([flutter, "--version", "--machine"], sdk, evidence / "relocated-sdk-version.log")
    text = version_bytes.decode("utf-8-sig")
    version = json.loads(text[text.index("{"):])
    gates.require(version.get("frameworkRevision") == gates.FRAMEWORK and version.get("engineRevision") == gates.ENGINE
                  and Path(version.get("flutterRoot", "")).resolve() == sdk.resolve(),
                  "Flutter ran from a different SDK or reported an unrelocated root")
    write_json(evidence / "relocated-sdk-version.json", version)
    overlay.verify_overlay(sdk, arch)
    app = work / "candidate_smoke"
    run_logged([flutter, "create", "--empty", "--platforms=windows", "--project-name=candidate_smoke", app], work, evidence / "smoke-create.log")
    (app / "lib/main.dart").write_text("""import 'dart:convert';
import 'dart:io';
import 'package:flutter/widgets.dart';

void main(List<String> arguments) {
  WidgetsFlutterBinding.ensureInitialized();
  runApp(const Directionality(
    textDirection: TextDirection.ltr,
    child: Center(child: Text('Otzaria SDK test candidate')),
  ));
  WidgetsBinding.instance.addPostFrameCallback((_) async {
    await Future<void>.delayed(const Duration(milliseconds: 100));
    File(arguments.single).writeAsStringSync(jsonEncode({
      'firstFrameworkFrameCompleted': true,
      'purpose': 'combined-sdk-test-candidate-smoke',
    }));
    exit(0);
  });
}
""", encoding="utf-8")
    run_logged([flutter, "build", "windows", "--release", "--no-pub"], app, evidence / "smoke-build.log")
    # A normal Flutter invocation may refresh caches. Verify after the build,
    # and inspect both intermediate and emitted DLLs instead of assuming usage.
    overlay.verify_overlay(sdk, arch)
    output = app / f"build/windows/{arch}/runner/Release"
    ephemeral = app / "windows/flutter/ephemeral/flutter_windows.dll"
    emitted = output / "flutter_windows.dll"
    gates.require(gates.native.digest(ephemeral) == expected_dll and gates.native.digest(emitted) == expected_dll,
                  "Flutter emitted a stock or different DLL after the release-cache overlay")
    result_path = (evidence / "smoke-runtime.json").resolve()
    executable = output / "candidate_smoke.exe"
    run_logged([executable, result_path], output, evidence / "smoke-runtime.log", timeout=120)
    observed = gates.read_json(result_path)
    gates.require(observed == {"firstFrameworkFrameCompleted": True, "purpose": "combined-sdk-test-candidate-smoke"},
                  "The combined AOT app did not initialize and complete its framework frame")
    result = {
        "mode": "release", "architecture": arch, "flutterBinary": str(flutter), "flutterRoot": str(sdk.resolve()),
        "frameworkRevision": gates.FRAMEWORK, "compatibilityEngineVersion": gates.ENGINE,
        "customEngineSourceCommit": gates.CUSTOM, "emittedDllSha256": gates.native.digest(emitted),
        "ephemeralDllSha256": gates.native.digest(ephemeral), "appSnapshotSha256": gates.native.digest(output / "data/app.so"),
        "executableSha256": gates.native.digest(executable), "runtime": observed, "releaseApproval": False,
    }
    write_json(evidence / "combined-smoke.json", result)
    return result


def source_status(sdk):
    # Keep porcelain's leading index/worktree columns and unquoted path bytes.
    raw = subprocess.check_output(["git", "-C", str(sdk), "status", "--porcelain=v1", "-z", "--untracked-files=all"])
    return raw.decode("utf-8").split("\0")[:-1]


def reconstruct_omitted_fixture(sdk, evidence):
    """Recover only the reviewed tracked fixture omitted by the base SDK ZIP."""
    sdk = Path(sdk).resolve()
    target = sdk / OMITTED_FIXTURE
    report = {
        "schemaVersion": 1, "expectedFrameworkRevision": gates.FRAMEWORK,
        "path": OMITTED_FIXTURE, "expectedGitBlob": OMITTED_FIXTURE_BLOB,
        "expectedBytes": OMITTED_FIXTURE_BYTES, "reconstructed": False,
        "complete": False, "releaseApproval": False,
    }
    try:
        gates.require((sdk / ".git").is_dir(), "Source reconstruction requires the SDK's own Git checkout")
        report["frameworkRevision"] = git(sdk, "rev-parse", "HEAD")
        report["beforeGitStatus"] = source_status(sdk)
        gates.require(report["frameworkRevision"] == gates.FRAMEWORK,
                      "Source reconstruction requires the exact pinned framework HEAD")
        gates.require(report["beforeGitStatus"] in ([], [f" D {OMITTED_FIXTURE}"]),
                      f"Source reconstruction refuses other SDK changes: {report['beforeGitStatus']!r}")
        entry = git(sdk, "ls-tree", "HEAD", "--", OMITTED_FIXTURE)
        gates.require(entry == f"100644 blob {OMITTED_FIXTURE_BLOB}\t{OMITTED_FIXTURE}",
                      "The tracked fixture does not match its reviewed Git blob and mode")
        data = subprocess.check_output(["git", "-C", str(sdk), "cat-file", "blob", OMITTED_FIXTURE_BLOB])
        blob = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()
        gates.require(len(data) == OMITTED_FIXTURE_BYTES and blob == OMITTED_FIXTURE_BLOB,
                      "The fixture Git object bytes differ from the reviewed pin")
        gates.require(not target.is_symlink() and target.resolve().is_relative_to(sdk)
                      and not any(parent.is_symlink() for parent in target.parents if parent != sdk and parent.is_relative_to(sdk)),
                      "The tracked fixture path contains a symbolic entry")
        if report["beforeGitStatus"]:
            gates.require(not target.exists(), "The omitted tracked fixture must be missing, not replaced")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(data)
            report["reconstructed"] = True
        gates.require(target.is_file() and target.read_bytes() == data,
                      "The existing or reconstructed fixture differs from its exact Git bytes")
        report["fixture"] = {"gitBlob": blob, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        report["afterGitStatus"] = source_status(sdk)
        gates.require(not report["afterGitStatus"] and git(sdk, "rev-parse", "HEAD") == gates.FRAMEWORK,
                      f"SDK source is not pristine after fixture reconstruction: {report['afterGitStatus']!r}")
        report["complete"] = True
        return report
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        report["error"] = str(error)
        raise
    finally:
        if "afterGitStatus" not in report:
            try:
                report["afterGitStatus"] = source_status(sdk)
            except (OSError, subprocess.SubprocessError) as error:
                report["afterGitStatusError"] = str(error)
        write_json(evidence / "source-reconstruction.json", report)


def write_archive(sdk, output):
    tracked = set(subprocess.check_output(["git", "-C", str(sdk), "ls-files", "-z"]).decode("utf-8").split("\0")[:-1])
    temporary = output.with_suffix(".zip.part")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as package:
        for path in sorted(sdk.rglob("*")):
            relative = path.relative_to(sdk)
            if relative.as_posix() not in tracked and (".dart_tool" in relative.parts or "__pycache__" in relative.parts):
                continue
            gates.require(not path.is_symlink(), "A combined Windows SDK must not contain actual symlinks")
            if path.is_file():
                package.write(path, Path("flutter") / relative)
    temporary.replace(output)


def assemble(policy, arch, work, output, control_source):
    gates.validate_policy(policy)
    gates.require(os.name == "nt", "Assemble and smoke-test the candidate on native Windows")
    gates.require(os.environ.get("FLUTTER_HOST_ARCH") == arch, "The native Flutter host architecture must be explicit")
    gates.require(not work.exists(), "Use a new isolated work directory for the combined SDK")
    work.mkdir(parents=True)
    evidence = output / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    package_dir = output / "package"
    package_dir.mkdir(parents=True, exist_ok=True)
    inputs = work / "inputs"
    receipts = download_inputs(policy, arch, inputs, evidence)
    sdk_zip, binaries, gate, gate_sha = check_inputs(policy, arch, inputs, evidence, control_source, receipts)
    # The SDK helper already validated every ZIP member and rejected symlinks.
    extracted = work / "relocated-sdk"
    with zipfile.ZipFile(sdk_zip) as package:
        package.extractall(extracted)
    sdk = extracted / "flutter"
    source_reconstruction = reconstruct_omitted_fixture(sdk, evidence)
    engine_zip = inputs / "engine/complete" / f"flutter_windows-windows-{arch}-release.zip"
    provenance = {
        "schemaVersion": 1, "architecture": arch, "frameworkRevision": gates.FRAMEWORK,
        "compatibilityEngineVersion": gates.ENGINE, "customEngineSourceCommit": gates.CUSTOM,
        "customCompiledEngineContentHash": gates.COMPILED_CONTENT,
        "engineArchiveSha256": policy["architectures"][arch]["engineZipSha256"],
        "engineBinarySha256": binaries, "candidateGateSha256": gate_sha,
        "inputArtifacts": receipts, "nativeTestStatus": gate["nativeTestStatus"], "releaseApproval": False,
    }
    overlay.apply_overlay(sdk, engine_zip, arch, provenance)
    measured_smoke = smoke(sdk, arch, work, evidence, binaries["flutter_windows.dll"])
    # Exercise the exact saved baseline, then leave the SDK with custom release
    # bytes. The overlay verifier checks stamps and protected stock files too.
    restored = overlay.restore_overlay(sdk, arch)
    reapplied = overlay.apply_overlay(sdk, engine_zip, arch, provenance)
    overlay.verify_overlay(sdk, arch)
    gates.require(git(sdk, "rev-parse", "HEAD") == gates.FRAMEWORK
                  and not git(sdk, "status", "--porcelain"), "Combined SDK Git source is no longer pristine")
    internal = sdk / "bin/cache/otzaria-native-candidate"
    shutil.copyfile(evidence / "candidate-gate.json", internal / "candidate-gate.json")
    shutil.copyfile(evidence / "combined-smoke.json", internal / "combined-smoke.json")
    archive = package_dir / f"flutter-otzaria-3.50.1-windows-{arch}-native-test-candidate.zip"
    write_archive(sdk, archive)
    result = {
        "schemaVersion": 1, "purpose": "combined-sdk-test-candidate", "architecture": arch,
        "assemblyWorkflowCommit": os.environ.get("GITHUB_SHA"), "frameworkRevision": gates.FRAMEWORK,
        "compatibilityEngineVersion": gates.ENGINE, "customEngineSourceCommit": gates.CUSTOM,
        "customCompiledEngineContentHash": gates.COMPILED_CONTENT,
        "archive": {"file": archive.name, "sha256": gates.native.digest(archive), "bytes": archive.stat().st_size},
        "candidateGateSha256": gate_sha, "smoke": measured_smoke, "baselineRestoreExercised": True,
        "restoreResult": restored, "overlay": reapplied, "releaseApproval": False,
        "sourceReconstruction": source_reconstruction,
        "nativeModeScope": gate["nativeModeScope"], "inputArtifacts": receipts,
    }
    write_json(evidence / "combined-candidate-evidence.json", result)
    shutil.copyfile(evidence / "combined-candidate-evidence.json", package_dir / "combined-candidate-evidence.json")
    (package_dir / f"{archive.name}.sha256").write_text(f"{result['archive']['sha256']}  {archive.name}\n", encoding="utf-8")
    (package_dir / "READ-ME-TEST-CANDIDATE.txt").write_text(
        "Otzaria SDK TEST CANDIDATE - NOT APPROVED FOR RELEASE\n\n"
        "This combines the custom Flutter framework with a custom Windows RELEASE engine.\n"
        "Use this extracted SDK's bin/flutter.bat to build or run with --release.\n"
        "Debug, profile and flutter_tester still use the official engine.\n"
        "Flutter's engine revision remains the original compatibility pin; inspect the\n"
        "candidate provenance for the actual native source and DLL hashes.\n"
        "A forced precache or SDK upgrade can overwrite the custom release engine.\n"
        "Verify the cache and emitted application DLL against the candidate evidence.\n"
        "Exact original release binaries are retained under bin/cache/otzaria-native-candidate.\n"
        "Native test failures, if any, remain recorded; matching reviewed baseline\n"
        "assertions permit this candidate only and do not change the original release gate.\n",
        encoding="utf-8",
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "assemble"))
    parser.add_argument("--policy", type=Path, default=ROOT / "candidate-policy.json")
    parser.add_argument("--arch", choices=("x64", "arm64"))
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--control-source", type=Path)
    args = parser.parse_args()
    try:
        policy = gates.validate_policy(gates.read_json(args.policy))
        if args.command == "validate":
            print(json.dumps({"candidatePolicy": "ready", "releaseApproval": False}))
            return 0
        gates.require(args.arch and args.work_root and args.output and args.control_source, "Assembly requires architecture, work, output and control source paths")
        result = assemble(policy, args.arch, args.work_root.resolve(), args.output.resolve(), args.control_source.resolve())
        print(json.dumps({"candidate": result["archive"], "releaseApproval": False}))
        return 0
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile, ET.ParseError) as error:
        if args.output:
            write_json(args.output / "evidence/assembly-failure.json", {"error": str(error), "releaseApproval": False})
        print(f"Candidate assembly refused or failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
