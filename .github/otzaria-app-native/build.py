"""Build pinned Otzaria release binaries with a verified combined SDK candidate."""

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parent
APP = "e80947dc1c2dd8af9c8052f31b1e56dbf6c16884"
FRAMEWORK = "2289e3eb80a5dfcbaa0ee47b55e5d7cb22053626"
ENGINE = "4d35714800b9266b6693a58e1225ecd7e9e45ed7"
NATIVE = "eebeb072a742554c4ebce4ae09158455578afa7b"
CONTENT = "ecb4256ac52e7073bbf8d0ee0819c9973c73d72c"
DLL_SHA = {
    "x64": "a4a7a9951d573336697555cdcca13c2a561d9d9b62b60de6872f7ba95f388e7c",
    "arm64": "1434034d7a242abdae411f0bcb42a98c7b6e5d66c4400d3d8c11f2ddb6a8c50f",
}
RUST_HOST = {"x64": "x86_64-pc-windows-msvc", "arm64": "aarch64-pc-windows-msvc"}
PINNED_FILES = {
    "pubspec.lock": "8ce4ca814d1b6f00c192e5af44aef258147055cb267bf45eec8e5cbcdfebc9c4",
    ".github/otzaria-sdk.json": "441c2fd304126a1e73e640982c951347aa2388caaa4f2ea055d0f9b94c743413",
}
MODE_SCOPE = {"windowsRelease": "custom", "windowsDebug": "official",
              "windowsProfile": "official", "flutterTester": "official"}
PE_NAMES = {0x8664: "AMD64", 0xAA64: "ARM64", 0xA641: "ARM64EC", 0xA64E: "ARM64X"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8").strip()


def positive(value):
    return type(value) is int and value > 0


def is_hash(value, length):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def validate_policy(policy):
    require(policy.get("schemaVersion") == 1 and policy.get("enabled") is True,
            "App packaging is disabled until completed SDK artifacts and both ZIP hashes are pinned.")
    expected = {
        "repository": "palmoni5/flutter", "purpose": "otzaria-windows-native-test-candidate",
        "appRepository": "palmoni5/otzaria", "appCommit": APP,
        "frameworkRevision": FRAMEWORK, "compatibilityEngineVersion": ENGINE,
        "customEngineSourceCommit": NATIVE,
    }
    require(all(policy.get(key) == value for key, value in expected.items())
            and policy.get("releaseApproval") is False, "App/source identity or candidate scope changed.")
    assembly = policy.get("assembly", {})
    require(is_hash(assembly.get("workflowCommit"), 40) and positive(assembly.get("runId"))
            and assembly.get("workflowPath") == ".github/workflows/otzaria-sdk-native-candidate.yml",
            "The exact completed SDK producer workflow and run must be pinned.")
    require(set(policy.get("architectures", {})) == set(DLL_SHA), "Both native Windows targets are required.")
    for arch, spec in policy["architectures"].items():
        artifact = spec.get("artifact", {})
        require(positive(spec.get("runAttempt")) and positive(spec.get("jobId"))
                and spec.get("jobName") == f"Assemble test candidate ({arch})"
                and positive(artifact.get("id"))
                and artifact.get("name") == f"otzaria-sdk-native-test-candidate-windows-{arch}"
                and is_hash(artifact.get("sha256"), 64) and is_hash(spec.get("sdkZipSha256"), 64)
                and spec.get("engineDllSha256") == DLL_SHA[arch],
                f"Incomplete or mismatched {arch} SDK artifact/job/inner ZIP/DLL pins.")
    return policy


def record_app(app, evidence, phase, *, pristine=False):
    require(git(app, "rev-parse", "HEAD") == APP, "The app checkout is not the exact pinned commit.")
    origin = git(app, "remote", "get-url", "origin").removesuffix(".git").rstrip("/")
    require(origin == "https://github.com/palmoni5/otzaria", "The app origin is not palmoni5/otzaria.")
    status = subprocess.check_output(
        ["git", "-C", str(app), "status", "--porcelain=v1", "--untracked-files=normal"], encoding="utf-8")
    (evidence / f"app-status-{phase}.txt").write_text(status, encoding="utf-8")
    diff = subprocess.check_output(["git", "-C", str(app), "diff", "HEAD", "--binary"])
    (evidence / f"app-diff-{phase}.patch").write_bytes(diff)
    if pristine:
        require(not status, "The app checkout must start completely clean.")
    for relative in ("pubspec.yaml", *PINNED_FILES):
        current = (app / relative).read_bytes()
        committed = subprocess.check_output(["git", "-C", str(app), "show", f"{APP}:{relative}"])
        require(current == committed, f"The build modified pinned app input: {relative}")
        if relative in PINNED_FILES:
            require(digest(app / relative) == PINNED_FILES[relative], f"Wrong committed bytes for {relative}")
    pin = read_json(app / ".github/otzaria-sdk.json")
    require(pin.get("revision") == FRAMEWORK and pin.get("engineRevision") == ENGINE
            and pin.get("dartSdkVersion") == "3.14.0", "App SDK manifest differs from the required SDK.")
    result = {"commit": APP, "origin": origin, "gitStatus": status,
              "trackedDiffSha256": digest(evidence / f"app-diff-{phase}.patch"),
              "inputSha256": {name: digest(app / name) for name in ("pubspec.yaml", *PINNED_FILES)},
              "lockedInputsUnchanged": True}
    write_json(evidence / f"app-source-{phase}.json", result)
    return result


def producer_job(policy, arch, producer, evidence):
    spec, assembly = policy["architectures"][arch], policy["assembly"]
    run = producer.api_json(f"actions/runs/{assembly['runId']}")
    require(run.get("id") == assembly["runId"] and run.get("head_sha") == assembly["workflowCommit"]
            and run.get("status") == "completed" and run.get("path") == assembly["workflowPath"]
            and run.get("repository", {}).get("full_name") == "palmoni5/flutter"
            and str(run.get("head_branch", "")).startswith("otzaria-sdk-native/"),
            "The pinned SDK assembly run is incomplete or has a different source/workflow.")
    job = producer.api_json(f"actions/jobs/{spec['jobId']}")
    require(job.get("id") == spec["jobId"] and job.get("run_id") == assembly["runId"]
            and job.get("run_attempt") == spec["runAttempt"] and job.get("head_sha") == assembly["workflowCommit"]
            and job.get("name") == spec["jobName"] and job.get("status") == "completed"
            and job.get("conclusion") == "success", "The exact SDK assembly job did not succeed.")
    artifact = producer.api_json(f"actions/artifacts/{spec['artifact']['id']}")
    producer.downloader.validate_metadata(
        artifact, artifact_id=spec["artifact"]["id"], name=spec["artifact"]["name"],
        run_id=assembly["runId"], source_sha=assembly["workflowCommit"], digest=spec["artifact"]["sha256"])
    stamp = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp(job["started_at"]) <= stamp(artifact["created_at"]) <= stamp(job["completed_at"]),
            "The SDK artifact was not uploaded during the pinned successful job.")
    write_json(evidence / "sdk-producer-run.json", run)
    write_json(evidence / "sdk-producer-job.json", job)
    write_json(evidence / "sdk-artifact-metadata.json", artifact)
    return artifact


def verify_sdk_contract(policy, arch, sdk, package, producer, evidence):
    gates, overlay = producer.gates, producer.overlay
    spec = policy["architectures"][arch]
    combined = read_json(package / "combined-candidate-evidence.json")
    expected = {
        "schemaVersion": 1, "purpose": "combined-sdk-test-candidate", "architecture": arch,
        "assemblyWorkflowCommit": policy["assembly"]["workflowCommit"], "frameworkRevision": FRAMEWORK,
        "compatibilityEngineVersion": ENGINE, "customEngineSourceCommit": NATIVE,
        "customCompiledEngineContentHash": CONTENT, "nativeModeScope": MODE_SCOPE,
    }
    require(all(combined.get(key) == value for key, value in expected.items())
            and combined.get("releaseApproval") is False and combined.get("baselineRestoreExercised") is True,
            "Combined SDK evidence has a different identity or lacks the completed candidate gates.")
    inner_name = f"flutter-otzaria-3.50.1-windows-{arch}-native-test-candidate.zip"
    inner = package / inner_name
    require(combined.get("archive") == {"file": inner_name, "sha256": spec["sdkZipSha256"],
                                       "bytes": inner.stat().st_size}, "The inner SDK archive evidence differs.")
    manifest = overlay.verify_overlay(sdk, arch)
    require(manifest.get("schemaVersion") == 1 and manifest == combined.get("overlay"),
            "The active SDK manifest differs from the producer's evidence.")
    require(combined.get("restoreResult") == {**manifest, "state": "restored"},
            "The exact SDK baseline restore was not recorded.")
    provenance = manifest["provenance"]
    require(provenance.get("customCompiledEngineContentHash") == CONTENT
            and provenance["engineBinarySha256"]["flutter_windows.dll"] == DLL_SHA[arch],
            "The compiled native identity or actual custom DLL pin differs.")
    internal = sdk / "bin/cache/otzaria-native-candidate"
    gate = read_json(internal / "candidate-gate.json")
    require(digest(internal / "candidate-gate.json") == combined.get("candidateGateSha256")
            == provenance.get("candidateGateSha256"), "Candidate gate bytes differ from the verified provenance.")
    for key in ("schemaVersion", "purpose", "architecture", "frameworkRevision", "compatibilityEngineVersion",
                "customEngineSourceCommit", "customCompiledEngineContentHash", "nativeModeScope"):
        require(gate.get(key) == expected[key], f"Candidate gate identity differs: {key}")
    require(gate.get("candidateTestGatePassed") is True and gate.get("releaseApproval") is False,
            "The embedded candidate gate did not pass.")
    assembly_policy = gates.validate_policy(read_json(producer.ROOT / "candidate-policy.json"))
    require(gate.get("policySha256") == gates.object_digest(assembly_policy), "Producer policy differs from the SDK gate.")
    require(gate.get("inputArtifacts") == combined.get("inputArtifacts") == provenance.get("inputArtifacts"),
            "Candidate input artifact receipts are inconsistent.")
    for kind, (record, run_id, source) in producer.artifact_inputs(assembly_policy, arch).items():
        gates.validate_receipt(gate["inputArtifacts"][kind], record, run_id, source)
    native_status = gate.get("nativeTestStatus", {})
    require(native_status == provenance.get("nativeTestStatus")
            and native_status.get("measurementComplete") is True
            and native_status.get("requiredCustomTestsPassed") is True
            and native_status.get("releaseApproval") is False
            and native_status.get("reviewedBaselineFailures") == assembly_policy["reviewedBaselineFailures"],
            "The reviewed native test status was lost or changed.")
    smoke = read_json(internal / "combined-smoke.json")
    require(smoke == combined.get("smoke") and smoke.get("mode") == "release"
            and smoke.get("architecture") == arch and smoke.get("frameworkRevision") == FRAMEWORK
            and smoke.get("compatibilityEngineVersion") == ENGINE and smoke.get("customEngineSourceCommit") == NATIVE
            and smoke.get("emittedDllSha256") == smoke.get("ephemeralDllSha256") == DLL_SHA[arch]
            and smoke.get("runtime") == {"firstFrameworkFrameCompleted": True, "purpose": "combined-sdk-test-candidate-smoke"}
            and smoke.get("releaseApproval") is False, "The completed SDK producer smoke evidence differs.")
    for source, name in [(package / "combined-candidate-evidence.json", "sdk-combined-candidate-evidence.json"),
                         (internal / "candidate-gate.json", "sdk-candidate-gate.json"),
                         (internal / "combined-smoke.json", "sdk-producer-smoke.json"),
                         (internal / arch / "manifest.json", "sdk-active-manifest.json")]:
        shutil.copyfile(source, evidence / name)
    return {"nativeTestStatus": native_status, "originalNativeArtifactStatus": gate["originalNativeArtifactStatus"],
            "candidateGateSha256": combined["candidateGateSha256"], "producerSmokeVerified": True}


VC_RUNTIME_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$arch = $env:FLUTTER_HOST_ARCH
if ($arch -eq 'x64') {
    $url = 'https://download.visualstudio.microsoft.com/download/pr/ebdab8e5-1d7b-4d9f-a11b-cbb1720c3b12/843068991DAAA1F73AD9F6239BCE4D0F6A07A51F18C37EA2A867E9BECA71295C/VC_redist.x64.exe'
    $installer = Join-Path $env:RUNNER_TEMP 'otzaria-vc-redist-x64.exe'
    Invoke-WebRequest -Uri $url -OutFile $installer
    $expected = '843068991daaa1f73ad9f6239bce4d0f6a07a51f18c37ea2a867e9beca71295c'
    if ((Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant() -cne $expected) {
        throw 'The pinned VC++ Redistributable checksum differs.'
    }
    $process = Start-Process -FilePath $installer -ArgumentList '/install','/quiet','/norestart' -Wait -PassThru
    if ($process.ExitCode -notin @(0, 1638, 3010)) { throw "VC runtime install failed: $($process.ExitCode)" }
    $version = (Get-Item (Join-Path $env:SystemRoot 'System32\msvcp140.dll')).VersionInfo.FileVersionRaw
    if ($version -lt [version]'14.51.36247.0') { throw "VC++ runtime is older than the app CI minimum: $version" }
}
$destination = Join-Path $env:OTZARIA_APP_ROOT "installer\vcredist\$arch"
New-Item -ItemType Directory -Force -Path $destination | Out-Null
$files = @('msvcp140.dll', 'msvcp140_1.dll', 'msvcp140_2.dll', 'msvcp140_atomic_wait.dll',
    'msvcp140_codecvt_ids.dll', 'vcruntime140.dll',
    'vcruntime140_threads.dll', 'concrt140.dll', 'vccorlib140.dll')
# The FH4 runtime is for x64; System32 on an ARM64 runner also contains its x64 copy.
if ($arch -eq 'x64') { $files += 'vcruntime140_1.dll' }
$records = @()
foreach ($name in $files) {
    $source = Join-Path $env:SystemRoot "System32\$name"
    if (Test-Path -LiteralPath $source) {
        $target = Join-Path $destination $name
        Copy-Item -LiteralPath $source -Destination $target
        $records += @{ file = $name; version = (Get-Item $target).VersionInfo.FileVersion;
            sha256 = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() }
    }
}
foreach ($required in 'msvcp140.dll', 'vcruntime140.dll') {
    if (-not (Test-Path -LiteralPath (Join-Path $destination $required))) { throw "Missing runtime $required" }
}
$records | ConvertTo-Json -Depth 4 | Set-Content -Encoding utf8 (Join-Path $env:OTZARIA_EVIDENCE 'vcredist.json')
"""


def inspect_pe(path, arch):
    with path.open("rb") as stream:
        header = stream.read(64)
        require(len(header) == 64 and header[:2] == b"MZ", f"Missing DOS header: {path.name}")
        offset = struct.unpack_from("<I", header, 60)[0]
        require(64 <= offset <= 1024 * 1024, f"Invalid PE header offset: {path.name}")
        stream.seek(offset)
        pe = stream.read(6)
    require(len(pe) == 6 and pe[:4] == b"PE\0\0", f"Missing PE header: {path.name}")
    machine = struct.unpack_from("<H", pe, 4)[0]
    # ARM64X supports classic ARM64; standalone ARM64EC uses a different ABI.
    allowed = {0x8664} if arch == "x64" else {0xAA64, 0xA64E}
    return {"machine": f"0x{machine:04x}", "architecture": PE_NAMES.get(machine, "unknown"),
            "compatibleWithTarget": machine in allowed}


def inventory_release(app, release, arch, evidence):
    inventory = {}
    errors = []
    for path in sorted(release.rglob("*")):
        require(not path.is_symlink() and path.resolve().is_relative_to(release), "Release bundle contains a symbolic entry.")
        if path.is_file():
            item = {"sha256": digest(path), "bytes": path.stat().st_size}
            if path.suffix.lower() in (".exe", ".dll"):
                try:
                    item["pe"] = inspect_pe(path, arch)
                    if not item["pe"]["compatibleWithTarget"]:
                        errors.append(f"{path.relative_to(release)}: PE machine {item['pe']['machine']} differs from {arch}")
                except ValueError as error:
                    item["peError"] = str(error)
                    errors.append(str(error))
            inventory[path.relative_to(release).as_posix()] = item
    write_json(evidence / "release-files.json", inventory)
    native_root = app / "build/native_assets/windows"
    native_assets = {}
    for source in sorted(native_root.rglob("*")):
        if source.is_file() and source.suffix.lower() in (".dll", ".exe"):
            relative = source.relative_to(native_root).as_posix()
            bundled = inventory.get(relative)
            source_sha = digest(source)
            if not bundled or bundled["sha256"] != source_sha:
                errors.append(f"Active native asset was not bundled intact: {relative}")
            native_assets[relative] = {"sourceSha256": source_sha, "bundled": bundled}
    if not native_assets:
        errors.append("The expected Windows Rust/native asset outputs were not found.")
    write_json(evidence / "native-assets.json", native_assets)
    write_json(evidence / "bundle-architecture-check.json", {"architecture": arch, "passed": not errors, "errors": errors})
    require(not errors, "Release bundle validation failed; inspect bundle-architecture-check.json and release-files.json.")
    return inventory, native_assets


def find_import_linker(app, evidence, run):
    build_dir = app / "build/windows/arm64"
    cache = build_dir / "CMakeCache.txt"

    def selected(value, source):
        tool = Path(value.strip().strip('"'))
        require(tool.is_absolute() and tool.name.lower() == "link.exe" and tool.is_file(),
                f"The explicit MSVC linker is unavailable: {source}: {value}")
        return {"path": str(tool.resolve()), "sha256": digest(tool), "source": source,
                "cmakeCacheSha256": digest(cache)}

    entries = [line for line in cache.read_text(encoding="utf-8-sig").splitlines()
               if re.match(r"\s*CMAKE_LINKER(?=[:=\s]|$)", line)]
    require(len(entries) <= 1, "CMakeCache contains multiple CMAKE_LINKER entries.")
    if entries:
        entry = re.fullmatch(r"CMAKE_LINKER:[A-Z_]+=(.*)", entries[0])
        require(entry is not None, "CMakeCache contains a malformed CMAKE_LINKER entry.")
        return selected(entry[1], "CMakeCache.txt:CMAKE_LINKER")
    # Visual Studio generators may keep the exact compiler tools in this file instead.
    for config in sorted(build_dir.glob("CMakeFiles/*/CMakeCXXCompiler.cmake")):
        contents = config.read_text(encoding="utf-8-sig")
        for key in ("CMAKE_LINKER", "CMAKE_CXX_COMPILER"):
            values = re.findall(rf'(?m)^set\({key} "([^"\r\n]*)"\)', contents)
            require(len(values) <= 1, f"Multiple {key} entries in {config.name}.")
            if values:
                value = values[0] if key == "CMAKE_LINKER" else str(Path(values[0]).with_name("link.exe"))
                if key == "CMAKE_LINKER" or Path(value).is_file():
                    return selected(value, f"{config.relative_to(build_dir).as_posix()}:{key}")
    # Use the installed Microsoft tool if CMake recorded neither absolute tool path.
    locators = [Path(found)] if (found := shutil.which("vswhere.exe")) else []
    for name in ("ProgramFiles(x86)", "ProgramFiles", "ProgramW6432"):
        if os.environ.get(name):
            locators.append(Path(os.environ[name]) / "Microsoft Visual Studio/Installer/vswhere.exe")
    vswhere = next((path for path in locators if path.is_file()), None)
    require(vswhere is not None, "CMake did not record its linker and Microsoft's vswhere.exe was not found.")
    raw = run("runtime-imports-vswhere.log", [vswhere, "-all", "-products", "*", "-prerelease",
                                           "-format", "json", "-utf8"], timeout=60)
    installations = json.loads(raw.decode("utf-8-sig"))
    require(isinstance(installations, list), "vswhere did not return an installation list.")
    for installation in installations:
        root = Path(installation["installationPath"]) / "VC/Tools/MSVC"
        versions = sorted((path for path in root.glob("*") if path.is_dir()
                           and re.fullmatch(r"\d+(?:\.\d+)+", path.name)),
                          key=lambda path: tuple(map(int, path.name.split("."))), reverse=True)
        for version in versions:
            for host, target in (("Hostarm64", "arm64"), ("Hostx64", "arm64"), ("Hostx64", "x64")):
                tool = version / "bin" / host / target / "link.exe"
                if tool.is_file():
                    return selected(str(tool), f"vswhere:{installation['installationPath']}")
    raise ValueError("No installed MSVC link.exe was found for the ARM64 import check.")


def parse_msvc_imports(raw, binary):
    text = raw.decode("utf-8-sig")
    dumps = re.findall(r"(?m)^Dump of file ([^\r\n]+)\r?$", text)
    require(re.search(r"(?m)^Microsoft \(R\) COFF/PE Dumper Version \S+", text)
            and len(dumps) == 1 and Path(dumps[0].strip().strip('"')).resolve() == binary.resolve()
            and re.search(r"(?m)^File Type: (?:DLL|EXECUTABLE IMAGE)\r?$", text)
            and re.search(r"(?m)^\s*Summary\s*$", text),
            f"Unrecognized or incomplete Microsoft /IMPORTS output for {binary.name}.")
    modules = sorted(set(name.lower() for name in re.findall(r"(?im)^[ \t]+(\S+\.dll)[ \t]*\r?$", text)))
    # /IMPORTS reports ordinary and delay imports; inspect the raw text as well
    # so an unexpected module-line format cannot hide the specifically omitted DLL.
    return modules, "vcruntime140_1.dll" in text.lower()


def verify_arm64_runtime_imports(app, release, inventory, evidence, run):
    result = {"schemaVersion": 1, "architecture": "arm64", "omittedRuntime": "vcruntime140_1.dll",
              "method": "Microsoft link /dump /imports (ordinary and delay-loaded imports)",
              "passed": False, "files": {}}
    report = evidence / "arm64-runtime-imports.json"
    (evidence / "runtime-imports").mkdir(parents=True, exist_ok=True)
    try:
        result["tool"] = find_import_linker(app, evidence, run)
        for index, (relative, item) in enumerate(inventory.items()):
            if "pe" not in item:
                continue
            binary = release / relative
            require(digest(binary) == item["sha256"], f"PE changed before import inspection: {relative}")
            log = f"runtime-imports/{index:03d}-{binary.name}.log"
            raw = run(log, [result["tool"]["path"], "/dump", "/imports", binary], timeout=60)
            modules, omitted_module_seen = parse_msvc_imports(raw, binary)
            result["files"][relative] = {"sha256": item["sha256"], "modules": modules,
                                         "rawLog": log, "rawLogSha256": hashlib.sha256(raw).hexdigest()}
            require(not omitted_module_seen, f"ARM64 PE still imports the omitted x64 runtime: {relative}")
        require("flutter_windows.dll" in result["files"].get("otzaria.exe", {}).get("modules", []),
                "The import parser did not find otzaria.exe's required flutter_windows.dll dependency.")
        result["passed"] = True
    except Exception as error:
        result["error"] = str(error)
        raise
    finally:
        write_json(report, result)
    return {"passed": True, "checkedFiles": len(result["files"]), "omittedRuntime": result["omittedRuntime"],
            "evidenceFile": report.name, "evidenceSha256": digest(report)}


def build(policy, arch, app, assembly_source, work, output):
    require(os.name == "nt" and os.environ.get("FLUTTER_HOST_ARCH") == arch,
            "Build with the explicitly selected native Windows SDK architecture.")
    require(sys.version_info >= (3, 11), "The existing verified native helpers require Python 3.11 or newer.")
    evidence = output / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    write_json(evidence / "requested-build-policy.json", policy)
    require(not work.exists(), "Use a fresh isolated work directory; existing SDKs are never overlaid.")
    initial = record_app(app, evidence, "before", pristine=True)
    require(git(assembly_source, "rev-parse", "HEAD") == policy["assembly"]["workflowCommit"]
            and not git(assembly_source, "status", "--porcelain", "--untracked-files=no"),
            "The original SDK verifier source must be clean and pinned to the producing commit.")
    sys.path.insert(0, str(assembly_source / ".github/otzaria-sdk-native"))
    import assemble as producer
    require(producer.gates.FRAMEWORK == FRAMEWORK and producer.gates.ENGINE == ENGINE
            and producer.gates.CUSTOM == NATIVE, "The existing SDK validators target a different SDK.")
    work.mkdir(parents=True)
    artifact_metadata = producer_job(policy, arch, producer, evidence)
    spec = policy["architectures"][arch]
    package = work / "sdk-package"
    receipt = producer.downloader.download(
        artifact_id=spec["artifact"]["id"], name=spec["artifact"]["name"],
        run_id=policy["assembly"]["runId"], source_sha=policy["assembly"]["workflowCommit"],
        digest=spec["artifact"]["sha256"], destination=package, evidence=evidence / "sdk-download.json")
    producer.gates.validate_receipt(receipt, spec["artifact"], policy["assembly"]["runId"],
                                   policy["assembly"]["workflowCommit"])
    require(receipt["downloadedZip"]["bytes"] == artifact_metadata["size_in_bytes"], "SDK outer ZIP size differs.")
    inner = package / f"flutter-otzaria-3.50.1-windows-{arch}-native-test-candidate.zip"
    extracted = work / "sdk"
    inner_receipt = producer.downloader.verify_and_extract(inner, extracted, spec["sdkZipSha256"])
    write_json(evidence / "sdk-inner-zip.json", inner_receipt)
    sdk = extracted / "flutter"
    sdk_contract = verify_sdk_contract(policy, arch, sdk, package, producer, evidence)
    flutter, dart = sdk / "bin/flutter.bat", sdk / "bin/dart.bat"
    os.environ.update({
        "FLUTTER_ROOT": str(sdk), "FLUTTER_WINDOWING": "false", "FLUTTER_WINDOWS": "true",
        "PUB_CACHE": str(work / "pub-cache"), "RUSTUP_TOOLCHAIN": f"1.99.0-{RUST_HOST[arch]}",
        "OTZARIA_APP_ROOT": str(app), "OTZARIA_EVIDENCE": str(evidence),
        "PATH": os.pathsep.join([str(sdk / "bin"), str(sdk / "bin/cache/dart-sdk/bin"), os.environ["PATH"]]),
    })
    run = lambda name, command, timeout=1200: producer.run_logged(command, app, evidence / name, timeout=timeout)
    version_bytes = run("flutter-version.log", [flutter, "--version", "--machine"])
    text = version_bytes.decode("utf-8-sig")
    version = json.loads(text[text.index("{"):])
    require(version.get("frameworkRevision") == FRAMEWORK and version.get("engineRevision") == ENGINE
            and version.get("dartSdkVersion") == "3.14.0"
            and Path(version.get("flutterRoot", "")).resolve() == sdk, "The invoked SDK was not the relocated candidate.")
    write_json(evidence / "flutter-version.json", version)
    dart_version = run("dart-version.log", [dart, "--version"]).decode("utf-8-sig")
    require(re.search(rf"\bwindows_{arch}\b", dart_version), "Dart is not native to the selected architecture.")
    config = run("flutter-config.log", [flutter, "config", "--list"]).decode("utf-8-sig")
    require(re.search(r"(?m)^\s*enable-windowing:\s*(false|\(Not set\))(?:\s|$)", config),
            "Existing global windowing configuration conflicts with Otzaria's own multiview initialization.")
    require(not re.search(r"(?m)^\s*enable-windows-desktop:\s*false\b", config),
            "Windows desktop was disabled by existing global configuration.")
    rust = run("rust-version.log", ["rustc", "--version", "--verbose"]).decode("utf-8-sig")
    require(re.search(r"(?m)^release: 1\.99\.0\s*$", rust)
            and re.search(rf"(?m)^host: {RUST_HOST[arch]}\s*$", rust), "Rust version or native host differs.")
    run("cargo-version.log", ["cargo", "--version"])
    run("flutter-doctor.log", [flutter, "doctor", "-v"])
    producer.overlay.verify_overlay(sdk, arch)
    try:
        run("pub-get.log", [flutter, "pub", "get", "--enforce-lockfile"])
        record_app(app, evidence, "after-pub")
        producer.overlay.verify_overlay(sdk, arch)
        git_exe = Path(shutil.which("git") or "")
        bash = next((parent / "bin/bash.exe" for parent in git_exe.parents
                     if (parent / "bin/bash.exe").is_file()), None)
        require(bash is not None, "Git for Windows Bash is required by the existing native asset download helpers.")
        os.environ["OTZARIA_SQLITE_BASH"] = str(bash)
        os.environ["OTZARIA_ASSET_BASH"] = str(bash)
        run("prepare-sqlite.log", [sys.executable, app / "tool/ci/prepare_sqlite.py"])
        run("prepare-native.log", [sys.executable, app / "tool/ci/prepare_native_build_dependencies.py",
                                  "--platform", "windows", "--arch", arch, "--mode", "release", "--with-sentry"])
        run("settings-index.log", [dart, "run", "tool/generate_search_index.dart"])
        run("settings-l10n.log", [dart, "run", "tool/generate_settings_l10n.dart"])
        run("prepare-vcredist.log", ["pwsh", "-NoProfile", "-Command", VC_RUNTIME_SCRIPT])
        run("app-build.log", [flutter, "build", "windows", "--release", "--no-pub",
                              f"--dart-define=OTZARIA_BUILD_COMMIT={APP}"], timeout=3000)
    finally:
        final_source = record_app(app, evidence, "after-build")
    producer.overlay.verify_overlay(sdk, arch)
    release = app / f"build/windows/{arch}/runner/Release"
    copies = {
        "sdk": sdk / f"bin/cache/artifacts/engine/windows-{arch}-release/flutter_windows.dll",
        "ephemeral": app / "windows/flutter/ephemeral/flutter_windows.dll",
        "release": release / "flutter_windows.dll",
    }
    hashes = {name: digest(path) for name, path in copies.items()}
    require(set(hashes.values()) == {DLL_SHA[arch]}, "The SDK/ephemeral/Release engine DLLs do not match the candidate.")
    producer.overlay.pe_machine(release / "otzaria.exe", arch)
    require((release / "data/app.so").is_file() and (release / "data/icudtl.dat").is_file(),
            "The Release bundle lacks its AOT or ICU data.")
    for record in read_json(evidence / "vcredist.json"):
        require(digest(release / record["file"]) == record["sha256"], "The bundled VC runtime differs from staged bytes.")
    inventory, native_assets = inventory_release(app, release, arch, evidence)
    runtime_imports = (verify_arm64_runtime_imports(app, release, inventory, evidence, run)
                       if arch == "arm64" else {"applicable": False, "reason": "x64 includes vcruntime140_1.dll"})
    package_out = output / "package"
    package_out.mkdir(parents=True, exist_ok=True)
    archive = package_out / f"otzaria-{APP[:12]}-windows-{arch}-native-test-candidate.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as zipped:
        for path in sorted(release.rglob("*")):
            zipped.write(path, path.relative_to(release).as_posix())
    for relative, name in [("pubspec.yaml", "app-pubspec.yaml"), ("pubspec.lock", "app-pubspec.lock"),
                           (".github/otzaria-sdk.json", "app-sdk-pin.json")]:
        shutil.copyfile(app / relative, evidence / name)
    result = {
        "schemaVersion": 1, "purpose": policy["purpose"], "architecture": arch,
        "workflowCommit": os.environ.get("GITHUB_SHA"), "workflowRunId": os.environ.get("GITHUB_RUN_ID"),
        "runnerImage": os.environ.get("ImageVersion"), "appRepository": policy["appRepository"],
        "appCommit": APP, "frameworkRevision": FRAMEWORK, "compatibilityEngineVersion": ENGINE,
        "customEngineSourceCommit": NATIVE, "engineDllSha256": hashes,
        "sdkArtifact": receipt, "sdkInnerZip": inner_receipt, "sdkContract": sdk_contract,
        "appSourceBefore": initial, "appSourceAfter": final_source,
        "archive": {"file": archive.name, "sha256": digest(archive), "bytes": archive.stat().st_size},
        "files": len(inventory), "nativeAssets": len(native_assets),
        "arm64RuntimeImports": runtime_imports,
        "buildAndDllVerificationPassed": True, "appUiTested": False, "releaseApproval": False,
        "scope": "Windows release compilation and complete portable bundle with verified custom DLL. Otzaria was not launched; existing widget/unit evidence is separate.",
        "contentScope": "Every generated Release file is packaged. Optional biographies, bundled library/plugin downloads and production credentials are not staged.",
    }
    write_json(evidence / "app-candidate-build.json", result)
    (package_out / f"{archive.name}.sha256").write_text(f"{result['archive']['sha256']}  {archive.name}\n", encoding="utf-8")
    (package_out / "READ-ME-TEST-CANDIDATE.txt").write_text(
        "Otzaria WINDOWS RELEASE TEST CANDIDATE - NOT APPROVED FOR RELEASE\n\n"
        f"Architecture: {arch}\nApp source: {APP}\nFramework: {FRAMEWORK}\n"
        f"Custom engine source: {NATIVE}\nCustom engine DLL SHA256: {DLL_SHA[arch]}\n\n"
        "The ZIP contains every file in the generated Release directory. Keep the\n"
        "whole extracted directory together; the executable alone is insufficient.\n"
        "This Release bundle runs from an extracted folder; it does not create an\n"
        "isolated portable profile. Without portable.marker beside otzaria.exe,\n"
        "it uses %APPDATA%\\otzaria and shares the existing installation's data and\n"
        "single-instance lock. A portable.marker file would select otzaria_data\n"
        "beside the executable; this package does not create that marker.\n"
        "Fully exit the existing Otzaria instance before opening this candidate.\n"
        "Closing only its window can leave it running. Otherwise the older running\n"
        "instance may be brought to the foreground instead of starting this build.\n\n"
        "This is an app build, not a full library/content installer. Optional\n"
        "biographies, bundled library/plugin downloads and production credentials\n"
        "were not staged. Biographies can arrive through the normal library update;\n"
        "Google Calendar uses the repository's unconfigured fork placeholder.\n\n"
        "Compilation, bundle/native-asset architecture and custom engine DLL bytes\n"
        "were verified. This job did not launch Otzaria or perform a full UI test.\n"
        "The separate evidence artifact records source changes, SDK gates, complete\n"
        "file hashes and the existing native-test status without changing its scope.\n",
        encoding="utf-8",
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "build"))
    parser.add_argument("--policy", type=Path, default=ROOT / "candidate-policy.json")
    parser.add_argument("--arch", choices=tuple(DLL_SHA))
    parser.add_argument("--app-root", type=Path)
    parser.add_argument("--assembly-source", type=Path)
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        policy = validate_policy(read_json(args.policy))
        if args.command == "validate":
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as target:
                    target.write(f"assembly-commit={policy['assembly']['workflowCommit']}\n")
            print(json.dumps({"policy": "ready", "releaseApproval": False}))
            return 0
        require(all((args.arch, args.app_root, args.assembly_source, args.work_root, args.output)),
                "Build requires architecture, app, verifier source, isolated work and output paths.")
        result = build(policy, args.arch, args.app_root.resolve(), args.assembly_source.resolve(),
                       args.work_root.resolve(), args.output.resolve())
        print(json.dumps({"artifact": result["archive"], "appUiTested": False, "releaseApproval": False}))
        return 0
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        if args.output:
            write_json(args.output / "evidence/build-failure.json",
                       {"error": str(error), "buildAndDllVerificationPassed": False, "appUiTested": False, "releaseApproval": False})
        print(f"Otzaria candidate build refused or failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
