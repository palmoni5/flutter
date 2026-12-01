"""Measure the exact official baseline and custom Windows engine; never approve a release."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parent
SOURCE_REPOSITORY = "https://github.com/flutter/flutter.git"
CUSTOM_REPOSITORY = "https://github.com/palmoni5/flutter.git"
REVISION_FIELDS = (
    "frameworkRevision", "engineSourceRevision", "engineRevision",
    "engineArtifactRevision", "engineContentHash", "dartRevision",
    "skiaRevision", "depotToolsRevision", "comparedCustomBuildCommit", "comparedCustomContentHash",
)
TEST_TARGETS = (
    {
        "target": "common_cpp_unittests", "filter": "AccessibilityBridgeTest.*",
        "requiredTests": ["AccessibilityBridgeTest.BasicTest"],
        "requiredSuites": ["AccessibilityBridgeTest"],
    },
    {
        "target": "accessibility_unittests", "filter": "*",
        "requiredTests": ["AXPlatformNodeTextProviderTest.ITextProviderRangeFromChildMultipleChildren"],
        "requiredSuites": ["AXPositionTest", "AXPlatformNodeTextProviderTest"],
    },
    {
        "target": "flutter_windows_unittests",
        "filter": "KeyboardTest.*:KeyboardKeyEmbedderHandlerTest.*:EGLManagerTest.*",
        "requiredTests": ["KeyboardTest.DeadKeyTwiceThenLetter"],
        "requiredSuites": ["KeyboardTest", "KeyboardKeyEmbedderHandlerTest", "EGLManagerTest"],
    },
)


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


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


def measure(source, output, target, phase="baseline"):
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
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"### Native {phase} measurement\n\nOutcome: **{report['outcome']}**. This measurement does not approve an engine release.\n\n")
            for name in report["failureNames"]:
                stream.write(f"- Failed assertion: `{name}`\n")
    print(json.dumps({key: report[key] for key in ("outcome", "measurementComplete", "allTestsPassed", "releaseApproval")}))
    return 0 if report["measurementComplete"] else 1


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
    parser.add_argument("command", choices=("validate", "source", "stamp", "measure", "custom"))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--dependencies", action="store_true")
    args = parser.parse_args()
    target = load_target()
    if args.command == "validate":
        print(json.dumps(target))
    elif args.command == "source":
        write_json(args.out, check_source(args.source, target, args.dependencies))
    elif args.command == "stamp":
        check_stamp(read_json(args.out), target)
    elif args.command == "measure":
        return measure(args.source, args.out, target)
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
        code = measure(args.source, args.out, target, phase="custom")
        if (args.out.parent / "baseline/measurement.json").is_file():
            compare_measurements(args.out.parent)
        return code
    return 0


if __name__ == "__main__":
    sys.exit(main())
