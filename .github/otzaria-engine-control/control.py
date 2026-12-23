"""Measure the exact official baseline and custom Windows engine; never approve a release."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile


ROOT = Path(__file__).resolve().parent
SOURCE_REPOSITORY = "https://github.com/flutter/flutter.git"
CUSTOM_REPOSITORY = "https://github.com/palmoni5/flutter.git"
WINDOWS_AOT_FIXTURE = "gen/flutter/shell/platform/windows/assets/app_elf_snapshot.so"
# accessibility_bridge_windows_unittests.cc hard-codes this dummy project path. A release engine
# does not start without AOT data there, and every test then dereferences a missing bridge.
DUMMY_PROJECT_AOT = Path("C:/foo/aot.so")
WINDOWS_KERNEL_FIXTURE = "gen/flutter/shell/platform/windows/assets/kernel_blob.bin"
REVISION_FIELDS = (
    "frameworkRevision", "engineSourceRevision", "engineRevision",
    "engineArtifactRevision", "engineContentHash", "dartRevision",
    "skiaRevision", "depotToolsRevision", "comparedCustomBuildCommit", "comparedCustomContentHash",
)
TEST_TARGETS = (
    {
        "target": "common_cpp_unittests", "filter": "AccessibilityBridgeTest.*:TextInputModel.*",
        "requiredTests": ["AccessibilityBridgeTest.BasicTest"],
        "requiredSuites": ["AccessibilityBridgeTest", "TextInputModel"],
    },
    {
        "target": "accessibility_unittests", "filter": "*",
        "requiredTests": ["AXPlatformNodeTextProviderTest.ITextProviderRangeFromChildMultipleChildren"],
        "requiredSuites": ["AXPositionTest", "AXPlatformNodeTextProviderTest"],
    },
    {
        "target": "flutter_windows_unittests",
        "filter": "KeyboardTest.*:KeyboardKeyEmbedderHandlerTest.*:EGLManagerTest.*:AccessibilityBridgeWindows.*",
        "requiredTests": ["KeyboardTest.DeadKeyTwiceThenLetter"],
        "requiredSuites": ["KeyboardTest", "KeyboardKeyEmbedderHandlerTest", "EGLManagerTest", "AccessibilityBridgeWindows"],
    },
)


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_windows_aot_fixture(build_dir):
    """Match WindowsTestContext's executable-relative AOT path in release mode."""
    build_dir = Path(build_dir)
    source = build_dir / WINDOWS_AOT_FIXTURE
    destination = build_dir / "aot.so"
    if not source.is_file() or source.is_symlink() or source.stat().st_size == 0:
        raise ValueError(f"Generated Windows AOT fixture is missing or empty: {source}")
    if destination.is_symlink():
        raise ValueError("The executable-relative AOT fixture must not be a symlink")
    expected = digest(source)
    shutil.copyfile(source, destination)
    if digest(destination) != expected or destination.stat().st_size != source.stat().st_size:
        raise ValueError("Staged Windows AOT fixture differs from the generated fixture")
    return {
        "source": str(source.resolve()), "sourceRelativePath": WINDOWS_AOT_FIXTURE,
        "destination": str(destination.resolve()), "destinationRelativePath": "aot.so",
        "sha256": expected, "sizeBytes": source.stat().st_size, "verified": True,
    }


def stage_dummy_project_aot(staged):
    destination = Path(DUMMY_PROJECT_AOT)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(staged["destination"], destination)
    if digest(destination) != staged["sha256"]:
        raise ValueError("The dummy project AOT fixture differs from the generated fixture")
    return {"destination": str(destination), "sha256": staged["sha256"], "verified": True}


def git(source, *args):
    return subprocess.check_output(
        ["git", "-C", str(source), *args], text=True, encoding="utf-8"
    ).strip()


def load_target(root=ROOT):
    target = read_json(root / "target.json")
    if target.get("schemaVersion") != 1 or target.get("purpose") != "paired-native-baseline-measurement":
        raise ValueError("Expected the paired baseline and custom measurement target")
    if target.get("repository") != "palmoni5/flutter" or target.get("sourceRepository") != SOURCE_REPOSITORY:
        raise ValueError("The workflow must use palmoni5 and the source must use official Flutter")
    for field in REVISION_FIELDS:
        if not re.fullmatch(r"[0-9a-f]{40}", target.get(field, "")):
            raise ValueError(f"Expected a full immutable revision: {field}")
    if len({target[name] for name in ("engineSourceRevision", "engineRevision", "engineArtifactRevision")}) != 1:
        raise ValueError("This control requires the exact official engine source/artifact identity")
    # Compare all build inputs to the reviewed custom build, without its patch queue.
    custom_target = root.parent / "otzaria-engine/target.json"
    if custom_target.is_file():
        original = read_json(custom_target)
        fields = REVISION_FIELDS[:-2] + ("flutterVersion", "visualCppVersionPrefix", "windowsSdkVersion")
        if any(target[field] != original[field] for field in fields):
            raise ValueError("Baseline inputs differ from the custom engine build")
    return target


def check_stamp(stamp, target):
    if stamp.get("git_revision") != target["engineSourceRevision"] or stamp.get("content_hash") != target["engineContentHash"]:
        raise ValueError("The official engine stamp differs from the baseline identity")
    return stamp


def check_source(source, target, dependencies=False):
    source = Path(source)
    if git(source, "rev-parse", "HEAD") != target["engineSourceRevision"]:
        raise ValueError("Baseline HEAD is not the exact official engine commit")
    if git(source, "config", "--get", "remote.origin.url") != SOURCE_REPOSITORY:
        raise ValueError("Baseline source must come from the official Flutter repository")
    if git(source, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Baseline source contains tracked modifications")
    deps_bytes = (source / "DEPS").read_bytes()
    deps = deps_bytes.decode("utf-8")
    for key, field in (("dart_revision", "dartRevision"), ("skia_revision", "skiaRevision")):
        match = re.search(rf"['\"]{key}['\"]\s*:\s*['\"]([0-9a-f]{{40}})['\"]", deps)
        if not match or match.group(1) != target[field]:
            raise ValueError(f"Official DEPS differs from {field}")
    sdk_pin = git(source, "show", f"{target['frameworkRevision']}:bin/internal/engine.version")
    if sdk_pin != target["engineArtifactRevision"]:
        raise ValueError("The official SDK pins a different engine")
    revisions = {}
    if dependencies:
        for component in ("skia", "dart"):
            path = source / "engine/src/flutter/third_party" / component
            revision = git(path, "rev-parse", "HEAD")
            if revision != target[f"{component}Revision"] or git(path, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError(f"Baseline {component} is patched or at an unexpected revision")
            revisions[component] = revision
    return {
        "sourceRepository": SOURCE_REPOSITORY,
        "sourceCommit": target["engineSourceRevision"],
        "sourceTree": git(source, "rev-parse", "HEAD^{tree}"),
        "depsSha256": hashlib.sha256(deps_bytes).hexdigest(),
        "trackedSourceClean": True,
        "patchesApplied": [],
        "dependenciesVerified": dependencies,
        "dependencies": revisions,
    }


def check_gn(path, target, phase="baseline"):
    text = Path(path).read_text(encoding="utf-8-sig")
    expected = {
        "engine_version": target["engineRevision"],
        "content_hash": target["engineContentHash"] if phase == "baseline" else target["comparedCustomContentHash"],
        "dart_version": target["dartRevision"],
        "skia_version": target["skiaRevision"],
        "dart_sdk_verification_hash": target["dartRevision"][:10],
        "target_cpu": "x64",
        "flutter_runtime_mode": "release",
    }
    for key, value in expected.items():
        # tools/gn emits source defaults followed by --gn-args overrides.
        # GN evaluates repeated assignments in order, so the final value wins.
        matches = re.findall(rf'(?m)^{key}\s*=\s*"([^"\r\n]*)"\s*$', text)
        if not matches or matches[-1] != value:
            raise ValueError(f"GN input differs from the intended baseline: {key}")
    # tools/gn deliberately omits enable_lto on Windows, where this GN arg
    # does not exist. Keep the same --no-lto CLI as the custom build.
    if re.search(r"(?m)^enable_lto\s*=\s*true\s*$", text):
        raise ValueError("The baseline must not enable LTO")
    return expected


def inspect_gtest(path, exit_code, spec):
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    completed = [case for case in cases if case.get("status") == "run" and case.get("result") == "completed"]
    names = {f"{case.get('classname')}.{case.get('name')}" for case in completed}
    suites = {case.get("classname") for case in completed}
    missing = set(spec["requiredTests"]) - names
    missing_suites = set(spec["requiredSuites"]) - suites
    if not completed or missing or missing_suites:
        raise ValueError(f"Required baseline cases did not complete: tests={sorted(missing)}, suites={sorted(missing_suites)}")
    failures = []
    for case in cases:
        for item in (*case.findall("failure"), *case.findall("error")):
            failures.append({
                "test": f"{case.get('classname')}.{case.get('name')}",
                "type": item.tag, "message": item.get("message", ""), "detail": item.text or "",
            })
    if exit_code not in (0, 1) or bool(exit_code) != bool(failures):
        raise ValueError("The native exit code does not match completed assertion results")
    return {
        "measurementComplete": True, "allTestsPassed": not failures,
        "requiredTestsPassed": not any(item["test"] in spec["requiredTests"] for item in failures),
        "reportedCases": len(cases), "completedCases": len(completed),
        "skippedCases": sum(case.get("result") == "skipped" for case in cases),
        "disabledCases": sum(case.get("status") != "run" for case in cases),
        "requiredTests": spec["requiredTests"], "failures": failures,
    }


def run_logged(command, path, cwd):
    """Preserve raw output and stream it, without throwing on a test assertion."""
    with Path(path).open("wb") as output:
        process = subprocess.Popen([str(value) for value in command], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for line in process.stdout:
            output.write(line)
            output.flush()
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        return process.wait()


def native_config(root=ROOT):
    """Reuse the original strict source verifier without changing its policy."""
    directory = root.parent / "otzaria-engine"
    spec = importlib.util.spec_from_file_location("otzaria_native_build_config", directory / "build_config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target, manifest = module.load_config(directory)
    return module, directory, target, manifest


def custom_targets(manifest):
    result = []
    baseline = {spec["target"]: spec for spec in TEST_TARGETS}
    for spec in manifest["testTargets"]:
        name = Path(spec["binary"]).stem
        if name not in baseline or spec["filter"] != baseline[name]["filter"]:
            raise ValueError("Custom and baseline measurements must use identical binary filters")
        result.append({
            "target": name, "filter": spec["filter"],
            "requiredTests": spec["requiredTests"],
            "requiredSuites": baseline[name]["requiredSuites"],
        })
    if {spec["target"] for spec in result} != set(baseline) or len(result) != len(baseline):
        raise ValueError("Both phases must measure all three native test binaries")
    return result


def checkout_custom_source(source, target, output, runner=run_logged):
    source = Path(source)
    revision = target["comparedCustomBuildCommit"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("The custom source must be an immutable commit")
    if git(source, "rev-parse", "HEAD") != target["engineSourceRevision"] or git(source, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Custom transition requires the clean, exact baseline checkout")
    git(source, "remote", "set-url", "origin", CUSTOM_REPOSITORY)
    command = ["git", "-C", source, "fetch", "--no-tags", "--depth=1", "origin", revision]
    if runner(command, output / "custom-source-fetch.log", source) != 0:
        raise RuntimeError("Could not fetch the pinned custom source")
    # Checkout preserves ignored build outputs, allowing Ninja to reuse objects.
    if runner(["git", "-C", source, "checkout", "--detach", revision], output / "custom-source-checkout.log", source) != 0:
        raise RuntimeError("Could not check out the pinned custom source")
    if git(source, "rev-parse", "HEAD") != revision or git(source, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("The custom checkout is dirty or moved to a different revision")


def check_custom_source(source, target, module, directory, native_target, manifest):
    source = Path(source)
    if git(source, "config", "--get", "remote.origin.url") != CUSTOM_REPOSITORY:
        raise ValueError("Custom source must use palmoni5/flutter")
    proof = module.check_source(source, native_target, manifest, target["comparedCustomBuildCommit"], root=directory)
    dart = source / "engine/src/flutter/third_party/dart"
    if git(dart, "rev-parse", "HEAD") != target["dartRevision"] or git(dart, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("The custom phase changed the pinned Dart source")
    skia = source / "engine/src/flutter/third_party/skia"
    if git(skia, "rev-parse", "HEAD") != target["skiaRevision"]:
        raise ValueError("The custom phase changed the pinned Skia revision")
    expected = {entry["path"]: entry for entry in manifest["files"]["skia"]}
    if set(git(skia, "diff", "--name-only", "HEAD").splitlines()) != set(expected):
        raise ValueError("Custom Skia changed a different set of tracked files")
    for relative, entry in expected.items():
        if module.digest(skia / relative) != entry["patchedSha256"]:
            raise ValueError(f"The custom Skia bytes differ from the manifest: {relative}")
    proof["skiaPatchedFiles"] = {name: entry["patchedSha256"] for name, entry in expected.items()}
    proof["dartRevision"] = target["dartRevision"]
    proof["skiaRevision"] = target["skiaRevision"]
    return proof


def transition_to_custom(source, output, target):
    output.mkdir(parents=True, exist_ok=True)
    status = {"stage": "verify preserved baseline", "complete": False, "releaseApproval": False}
    try:
        status["baselineSource"] = check_source(source, target, dependencies=True)
        module, directory, native_target, manifest = native_config()
        status["stage"] = "checkout exact custom source"
        write_json(output / "source-transition.json", status)
        checkout_custom_source(source, target, output)
        # Validate the complete Flutter patch replay before touching external Skia.
        status["nativeSource"] = module.check_source(source, native_target, manifest, target["comparedCustomBuildCommit"], root=directory)
        skia = Path(source) / "engine/src/flutter/third_party/skia"
        if git(skia, "rev-parse", "HEAD") != target["skiaRevision"] or git(skia, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("Skia must be clean at the pinned base before applying the reviewed patch")
        status["stage"] = "apply exact external Skia queue"
        write_json(output / "source-transition.json", status)
        for index, patch in enumerate(manifest["skia"], start=1):
            path = directory / patch["file"]
            if module.digest(path) != patch["sha256"]:
                raise ValueError("Skia patch bytes differ from the manifest")
            for mode in ("check", "apply"):
                command = ["git", "-C", skia, "apply", "--whitespace=error-all"]
                if mode == "check":
                    command.append("--check")
                command.append(path)
                if run_logged(command, output / f"skia-{index}-{mode}.log", skia) != 0:
                    raise RuntimeError(f"Skia patch {mode} failed")
        status["customSource"] = check_custom_source(source, target, module, directory, native_target, manifest)
        status.update(stage="finished", complete=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        status["error"] = str(error)
        raise
    finally:
        write_json(output / "source-transition.json", status)
    return module, directory, native_target, manifest


def collect_suites(source, output, report, runner=run_logged, targets=TEST_TARGETS):
    engine = Path(source) / "engine/src"
    build_dir = engine / "out/host_release"
    ninja = Path(source) / "third_party/ninja/ninja.exe"
    for spec in targets:
        name = spec["target"]
        suite = {"target": name, "filter": spec["filter"], "measurementComplete": False}
        report["suites"].append(suite)
        try:
            report["stage"] = f"build {name}"
            write_json(output / "measurement.json", report)
            suite["buildExitCode"] = runner([ninja, "-C", build_dir, "-j", "3", name], output / f"{name}-build.log", engine)
            if suite["buildExitCode"] != 0:
                raise RuntimeError(f"Could not build {name}")
            binary = build_dir / f"{name}.exe"
            if not binary.is_file():
                raise RuntimeError(f"Native test executable is missing: {name}")
            suite["executableSha256"] = digest(binary)
            if name == "flutter_windows_unittests":
                report["stage"] = "stage generated Windows AOT fixture"
                write_json(output / "measurement.json", report)
                suite["aotFixture"] = stage_windows_aot_fixture(build_dir)
                suite["dummyProjectAot"] = stage_dummy_project_aot(suite["aotFixture"])
            report["stage"] = f"run {name}"
            write_json(output / "measurement.json", report)
            xml = output / f"{name}.xml"
            suite["testExitCode"] = runner([binary, f"--gtest_filter={spec['filter']}", f"--gtest_output=xml:{xml}"], output / f"{name}.log", build_dir)
            suite.update(inspect_gtest(xml, suite["testExitCode"], spec))
        except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
            suite["measurementError"] = str(error)
        # A failure in one binary must not suppress the other baseline measurement.
        write_json(output / "measurement.json", report)
    return report["suites"]


def archive_runtime_bundle(source, output, destination, report, targets):
    """Preserve the exact executables and assets before the next phase rebuilds them."""
    build_dir = Path(source) / "engine/src/out/host_release"
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    required = {
        "args.gn", "aot.so", "icudtl.dat", WINDOWS_AOT_FIXTURE, WINDOWS_KERNEL_FIXTURE,
        *(f"{spec['target']}.exe" for spec in targets),
    }
    for relative in required:
        path = build_dir / relative
        if not path.is_file() or path.is_symlink() or not path.stat().st_size:
            raise ValueError(f"Runtime replay dependency is missing or empty: {path}")
    for suite in report["suites"]:
        if digest(build_dir / f"{suite['target']}.exe") != suite.get("executableSha256"):
            raise ValueError("A native executable changed after it was measured")
    staged = next(suite for suite in report["suites"] if suite["target"] == "flutter_windows_unittests")["aotFixture"]
    if digest(build_dir / "aot.so") != staged["sha256"] or digest(build_dir / WINDOWS_AOT_FIXTURE) != staged["sha256"]:
        raise ValueError("The measured Windows AOT fixture changed before archiving")

    runtime_files = {build_dir / relative for relative in required}
    # Include dynamically loaded D3D/Vulkan libraries and their ICD manifests.
    for pattern in ("*.dll", "*.dat", "*.bin", "*.json"):
        runtime_files.update(path for path in build_dir.glob(pattern) if path.is_file())
    # GetFixturesPath is compiled as an absolute path. Preserve the generated
    # location sources as evidence, and keep the complete generated asset trees.
    generated = build_dir / "gen"
    for path in generated.rglob("*"):
        if path.is_file() and ("assets" in path.relative_to(generated).parts or path.name.startswith("_fl_") and path.suffix == ".cc"):
            runtime_files.add(path)
    inventory = {f"runtime/{path.relative_to(build_dir).as_posix()}": path for path in runtime_files}
    inventory.update({f"evidence/{path.relative_to(output).as_posix()}": path for path in Path(output).rglob("*") if path.is_file()})
    for name in ("official-engine-stamp.json", "target.json", "source-before-sync.json", "source-after-sync.json"):
        path = Path(output).parent / name
        if path.is_file():
            inventory[f"evidence/{name}"] = path

    files = []
    archive = destination / "native-test-runtime.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for relative, path in sorted(inventory.items()):
            if path.is_symlink():
                raise ValueError(f"Runtime files must not be symlinks: {path}")
            files.append({"path": relative, "sizeBytes": path.stat().st_size, "sha256": digest(path)})
            bundle.write(path, relative)
    helper_files = []
    for name in ("control.py", "target.json"):
        path = destination / name
        shutil.copyfile(ROOT / name, path)
        helper_files.append({"path": name, "sizeBytes": path.stat().st_size, "sha256": digest(path)})
    manifest = {
        "schemaVersion": 1, "purpose": "native-test-runtime-replay", "phase": report["phase"],
        "target": report["target"], "sourceCommit": report["sourceBeforeBuild"]["sourceCommit"],
        "sourceBeforeBuild": report["sourceBeforeBuild"], "sourceAfterBuild": report["sourceAfterBuild"],
        "workflowCommit": report.get("workflowCommit"), "workflowRun": report.get("workflowRun"),
        "runnerImage": report.get("runnerImage"), "visualCppVersion": report.get("visualCppVersion"),
        "windowsSdkVersion": report.get("windowsSdkVersion"), "gnIdentity": report["gnIdentity"],
        "originalBuildDirectory": str(build_dir.resolve()), "platform": "windows-x64",
        "restorePolicy": "Restore only into the absent originalBuildDirectory on a fresh Windows x64 runner; generated fixture paths are absolute.",
        "tests": list(targets), "aotFixture": staged, "releaseApproval": False,
        "measurementComplete": report["measurementComplete"],
        "allTestsPassed": report["allTestsPassed"], "requiredTestsPassed": report["requiredTestsPassed"],
        "archive": {"file": archive.name, "sizeBytes": archive.stat().st_size, "sha256": digest(archive)},
        "files": files, "helperFiles": helper_files,
        "rerunCommand": "python control.py rerun --runtime-bundle . --out <new-evidence-directory>",
    }
    write_json(destination / "runtime-manifest.json", manifest)
    verify_runtime_bundle(destination)
    return manifest


def verify_runtime_bundle(directory):
    directory = Path(directory)
    manifest = read_json(directory / "runtime-manifest.json")
    if manifest.get("schemaVersion") != 1 or manifest.get("purpose") != "native-test-runtime-replay" or manifest.get("releaseApproval") is not False:
        raise ValueError("Expected an unapproved native test runtime bundle")
    target = load_target(directory)
    phase = manifest.get("phase")
    expected_source = target["engineSourceRevision"] if phase == "baseline" else target["comparedCustomBuildCommit"]
    if phase not in ("baseline", "custom") or manifest["target"] != target or manifest["sourceCommit"] != expected_source:
        raise ValueError("Runtime bundle source identity differs from the pinned phase")
    if manifest["sourceBeforeBuild"] != manifest["sourceAfterBuild"] or manifest["sourceBeforeBuild"]["sourceCommit"] != expected_source:
        raise ValueError("Runtime bundle source changed during measurement")
    archive_info = manifest["archive"]
    if archive_info["file"] != "native-test-runtime.zip":
        raise ValueError("Unexpected runtime archive filename")
    archive = directory / archive_info["file"]
    if archive.stat().st_size != archive_info["sizeBytes"] or digest(archive) != archive_info["sha256"]:
        raise ValueError("Runtime archive hash or size differs from its manifest")
    for item in manifest["helperFiles"]:
        if item["path"] not in ("control.py", "target.json"):
            raise ValueError("Unexpected runtime replay helper")
        path = directory / item["path"]
        if path.stat().st_size != item["sizeBytes"] or digest(path) != item["sha256"]:
            raise ValueError("Runtime replay helper differs from the archived workflow")
    expected = {}
    for item in manifest["files"]:
        relative = PurePosixPath(item["path"])
        if relative.is_absolute() or ".." in relative.parts or "\\" in item["path"] or ":" in item["path"] or relative.parts[0] not in ("runtime", "evidence") or item["path"] in expected:
            raise ValueError("Unsafe or duplicate runtime archive path")
        expected[item["path"]] = item
    with zipfile.ZipFile(archive) as bundle:
        if len(bundle.namelist()) != len(expected) or set(bundle.namelist()) != set(expected):
            raise ValueError("Runtime archive inventory differs from its manifest")
        for name, item in expected.items():
            with bundle.open(name) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if bundle.getinfo(name).file_size != item["sizeBytes"] or actual != item["sha256"]:
                raise ValueError(f"Runtime archive member differs from its manifest: {name}")
    return manifest


def restore_runtime_bundle(directory):
    manifest = verify_runtime_bundle(directory)
    destination = Path(manifest["originalBuildDirectory"])
    if not destination.is_absolute() or destination.exists():
        raise ValueError("Runtime replay requires the original build directory to be absolute and absent")
    destination.mkdir(parents=True, exist_ok=False)
    archive = Path(directory) / manifest["archive"]["file"]
    with zipfile.ZipFile(archive) as bundle:
        for item in manifest["files"]:
            relative = PurePosixPath(item["path"])
            if relative.parts[0] != "runtime":
                continue
            path = destination.joinpath(*relative.parts[1:])
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(item["path"]) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
            if digest(path) != item["sha256"]:
                raise ValueError(f"Restored runtime file differs from the manifest: {path}")
    return manifest


def rerun_runtime_bundle(directory, output):
    if sys.platform != "win32" or os.environ.get("PROCESSOR_ARCHITECTURE", "").lower() not in ("amd64", "x86_64"):
        raise ValueError("Native runtime replay requires a Windows x64 runner")
    manifest = restore_runtime_bundle(directory)
    output.mkdir(parents=True, exist_ok=False)
    build_dir = Path(manifest["originalBuildDirectory"])
    stage_dummy_project_aot(manifest["aotFixture"])
    report = {
        "schemaVersion": 1, "purpose": "native-runtime-remeasurement", "phase": manifest["phase"],
        "target": manifest["target"], "recordedBuild": manifest,
        "suites": [], "releaseApproval": False,
        "workflowCommit": os.environ.get("GITHUB_SHA"), "workflowRunId": os.environ.get("GITHUB_RUN_ID"),
    }
    for spec in manifest["tests"]:
        name = spec["target"]
        suite = {"target": name, "filter": spec["filter"], "measurementComplete": False}
        report["suites"].append(suite)
        try:
            xml = output / f"{name}.xml"
            suite["testExitCode"] = run_logged([build_dir / f"{name}.exe", f"--gtest_filter={spec['filter']}", f"--gtest_output=xml:{xml.resolve()}"], output / f"{name}.log", build_dir)
            suite.update(inspect_gtest(xml, suite["testExitCode"], spec))
        except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
            suite["measurementError"] = str(error)
        write_json(output / "measurement.json", report)
    report["measurementComplete"] = len(report["suites"]) == 3 and all(item["measurementComplete"] for item in report["suites"])
    report["allTestsPassed"] = report["measurementComplete"] and all(item["allTestsPassed"] for item in report["suites"])
    report["requiredTestsPassed"] = report["measurementComplete"] and all(item["requiredTestsPassed"] for item in report["suites"])
    report["failureNames"] = sorted({item["test"] for suite in report["suites"] for item in suite.get("failures", [])})
    write_json(output / "measurement.json", report)
    return 0 if report["measurementComplete"] else 1


def measure(source, output, target, phase="baseline", runtime_output=None):
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "schemaVersion": 1, "purpose": target["purpose"], "target": target,
        "phase": phase,
        "measurementComplete": False, "allTestsPassed": False, "suites": [],
        "releaseApproval": False, "stage": "verify source",
        "workflowCommit": os.environ.get("GITHUB_SHA"),
        "workflowRun": f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{target['repository']}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}",
        "runnerImage": os.environ.get("ImageVersion"),
        "visualCppVersion": os.environ.get("OTZARIA_MSVC_VERSION"),
        "windowsSdkVersion": os.environ.get("OTZARIA_WINDOWS_SDK"),
    }
    try:
        write_json(output / "measurement.json", report)
        targets = TEST_TARGETS
        if phase == "custom":
            module, directory, native_target, manifest = native_config()
            targets = custom_targets(manifest)
            source_proof = lambda: check_custom_source(source, target, module, directory, native_target, manifest)
        else:
            source_proof = lambda: check_source(source, target, dependencies=True)
        report["sourceBeforeBuild"] = source_proof()
        report["officialEngineStamp"] = check_stamp(read_json(output.parent / "official-engine-stamp.json"), target)
        engine = Path(source) / "engine/src"
        report["stage"] = "configure"
        write_json(output / "measurement.json", report)
        command = [sys.executable, "flutter/tools/gn", "--runtime-mode", "release", "--no-lto", "--no-goma", "--no-rbe", "--windows-cpu=x64", "--enable-unittests", f'--gn-args=engine_version="{target["engineRevision"]}"']
        report["gnCommand"] = command
        if run_logged(command, output / "configure.log", engine) != 0:
            raise RuntimeError("Baseline GN configuration failed")
        args_path = engine / "out/host_release/args.gn"
        (output / "args.gn").write_bytes(args_path.read_bytes())
        report["gnIdentity"] = check_gn(args_path, target, phase)
        clang = engine / "flutter/buildtools/windows-x64/clang/bin/clang-cl.exe"
        if run_logged([clang, "--version"], output / "clang-version.txt", engine) != 0:
            raise RuntimeError("Could not record the pinned Clang compiler")
        collect_suites(source, output, report, targets=targets)
        report["sourceAfterBuild"] = source_proof()
        report["measurementComplete"] = all(suite["measurementComplete"] for suite in report["suites"]) and len(report["suites"]) == len(targets)
        report["allTestsPassed"] = report["measurementComplete"] and all(suite["allTestsPassed"] for suite in report["suites"])
        report["stage"] = "finished"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report["measurementError"] = str(error)
    report["outcome"] = "incomplete" if not report["measurementComplete"] else ("complete-all-tests-passed" if report["allTestsPassed"] else "complete-with-test-failures")
    report["failureNames"] = sorted({item["test"] for suite in report["suites"] for item in suite.get("failures", [])})
    report["requiredTestsPassed"] = report["measurementComplete"] and all(suite["requiredTestsPassed"] for suite in report["suites"])
    write_json(output / "measurement.json", report)
    runtime_saved = runtime_output is None
    if runtime_output is not None:
        try:
            archive_runtime_bundle(source, output, runtime_output, report, targets)
            runtime_saved = True
        except (OSError, ValueError, RuntimeError, KeyError, zipfile.BadZipFile) as error:
            report["runtimeArchiveError"] = str(error)
            write_json(output / "measurement.json", report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"### Native {phase} measurement\n\nOutcome: **{report['outcome']}**. This measurement does not approve an engine release.\n\n")
            for name in report["failureNames"]:
                stream.write(f"- Failed assertion: `{name}`\n")
    print(json.dumps({key: report[key] for key in ("outcome", "measurementComplete", "allTestsPassed", "releaseApproval")}))
    return 0 if report["measurementComplete"] and runtime_saved else 1


def compare_measurements(output):
    baseline = read_json(output / "baseline/measurement.json")
    custom = read_json(output / "custom/measurement.json")
    write_json(output / "comparison.json", {
        "measurementComplete": baseline.get("measurementComplete") is True and custom.get("measurementComplete") is True,
        "baselineAllTestsPassed": baseline.get("allTestsPassed", False),
        "customAllTestsPassed": custom.get("allTestsPassed", False),
        "customRequiredTestsPassed": custom.get("requiredTestsPassed", False),
        "baselineFailureNames": baseline.get("failureNames", []),
        "customFailureNames": custom.get("failureNames", []),
        "overlappingFailureNames": sorted(set(baseline.get("failureNames", [])) & set(custom.get("failureNames", []))),
        "failureOriginAssessment": "not determined automatically; compare full assertion details and XML, not only names",
        "releaseApproval": False,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "source", "stamp", "measure", "custom", "rerun"))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--runtime-out", type=Path)
    parser.add_argument("--runtime-bundle", type=Path)
    parser.add_argument("--dependencies", action="store_true")
    args = parser.parse_args()
    if args.command == "rerun":
        if args.runtime_bundle is None or args.out is None:
            parser.error("rerun requires --runtime-bundle and --out")
        return rerun_runtime_bundle(args.runtime_bundle, args.out)
    target = load_target()
    if args.command == "validate":
        print(json.dumps(target))
    elif args.command == "source":
        write_json(args.out, check_source(args.source, target, args.dependencies))
    elif args.command == "stamp":
        check_stamp(read_json(args.out), target)
    elif args.command == "measure":
        return measure(args.source, args.out, target, runtime_output=args.runtime_out)
    else:
        try:
            transition_to_custom(args.source, args.out, target)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            write_json(args.out / "measurement.json", {
                "phase": "custom", "measurementComplete": False, "allTestsPassed": False,
                "requiredTestsPassed": False, "failureNames": [], "releaseApproval": False,
                "outcome": "incomplete", "stage": "source transition", "measurementError": str(error),
            })
            print(str(error), file=sys.stderr)
            return 1
        code = measure(args.source, args.out, target, phase="custom", runtime_output=args.runtime_out)
        if (args.out.parent / "baseline/measurement.json").is_file():
            compare_measurements(args.out.parent)
        return code
    return 0


if __name__ == "__main__":
    sys.exit(main())
