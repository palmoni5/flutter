"""Measure the exact unpatched Windows engine baseline; never approve a release."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parent
SOURCE_REPOSITORY = "https://github.com/flutter/flutter.git"
REVISION_FIELDS = (
    "frameworkRevision", "engineSourceRevision", "engineRevision",
    "engineArtifactRevision", "engineContentHash", "dartRevision",
    "skiaRevision", "depotToolsRevision", "comparedCustomBuildCommit",
)
TEST_TARGETS = (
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
    if target.get("schemaVersion") != 1 or target.get("purpose") != "unpatched-native-baseline-measurement":
        raise ValueError("Expected the unpatched baseline measurement target")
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
        fields = REVISION_FIELDS[:-1] + ("flutterVersion", "visualCppVersionPrefix", "windowsSdkVersion")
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


def check_gn(path, target):
    text = Path(path).read_text(encoding="utf-8-sig")
    expected = {
        "engine_version": target["engineRevision"],
        "content_hash": target["engineContentHash"],
        "dart_version": target["dartRevision"],
        "skia_version": target["skiaRevision"],
        "dart_sdk_verification_hash": target["dartRevision"][:10],
        "target_cpu": "x64",
        "flutter_runtime_mode": "release",
    }
    for key, value in expected.items():
        match = re.search(rf'(?m)^{key}\s*=\s*"([^"\r\n]*)"\s*$', text)
        if not match or match.group(1) != value:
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


def measure(source, output, target):
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "schemaVersion": 1, "purpose": target["purpose"], "target": target,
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
        report["sourceBeforeBuild"] = check_source(source, target, dependencies=True)
        report["officialEngineStamp"] = check_stamp(read_json(output / "official-engine-stamp.json"), target)
        engine = Path(source) / "engine/src"
        report["stage"] = "configure"
        write_json(output / "measurement.json", report)
        command = [sys.executable, "flutter/tools/gn", "--runtime-mode", "release", "--no-lto", "--no-goma", "--no-rbe", "--windows-cpu=x64", "--enable-unittests", f'--gn-args=engine_version="{target["engineRevision"]}"']
        report["gnCommand"] = command
        if run_logged(command, output / "configure.log", engine) != 0:
            raise RuntimeError("Baseline GN configuration failed")
        args_path = engine / "out/host_release/args.gn"
        (output / "args.gn").write_bytes(args_path.read_bytes())
        report["gnIdentity"] = check_gn(args_path, target)
        clang = engine / "flutter/buildtools/windows-x64/clang/bin/clang-cl.exe"
        if run_logged([clang, "--version"], output / "clang-version.txt", engine) != 0:
            raise RuntimeError("Could not record the pinned Clang compiler")
        collect_suites(source, output, report)
        report["sourceAfterBuild"] = check_source(source, target, dependencies=True)
        report["measurementComplete"] = all(suite["measurementComplete"] for suite in report["suites"]) and len(report["suites"]) == len(TEST_TARGETS)
        report["allTestsPassed"] = report["measurementComplete"] and all(suite["allTestsPassed"] for suite in report["suites"])
        report["stage"] = "finished"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report["measurementError"] = str(error)
    report["outcome"] = "incomplete" if not report["measurementComplete"] else ("complete-all-tests-passed" if report["allTestsPassed"] else "complete-with-test-failures")
    write_json(output / "measurement.json", report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        failures = [item["test"] for suite in report["suites"] for item in suite.get("failures", [])]
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"### Official unpatched engine baseline\n\nOutcome: **{report['outcome']}**. This measurement does not approve an engine release.\n\n")
            for name in failures:
                stream.write(f"- Failed assertion: `{name}`\n")
    print(json.dumps({key: report[key] for key in ("outcome", "measurementComplete", "allTestsPassed", "releaseApproval")}))
    return 0 if report["measurementComplete"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "source", "stamp", "measure"))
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
    else:
        return measure(args.source, args.out, target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
