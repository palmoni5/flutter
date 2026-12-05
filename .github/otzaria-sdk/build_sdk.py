#!/usr/bin/env python3
"""Verify, test and package the pinned Otzaria Flutter framework SDK."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[2]
MANIFEST = Path(".github/otzaria-sdk/framework-patches.json")
WORKFLOW = ".github/workflows/otzaria-sdk.yml"
REQUIRED_TEST_FILES = {
    "test/rendering/paragraph_test.dart",
    "test/widgets/selectable_region_test.dart",
    "test/widgets/rich_text_test.dart",
    "test/widgets/text_test.dart",
    "test/widgets/ticker_mode_test.dart",
}
WINDOWS_CHECKOUT_CONFIG = {
    "core.autocrlf": "false",
    "core.eol": "lf",
    "core.symlinks": "false",
}


def run(args, *, root=ROOT, env=None, capture=True):
    return subprocess.run(
        [str(arg) for arg in args],
        cwd=root,
        env=env,
        check=True,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE if capture else None,
    ).stdout


def git(*args, root=ROOT, env=None):
    return run(["git", *args], root=root, env=env).strip()


def digest(path):
    sha = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def checked_path(root, relative):
    if not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative or relative.startswith("/"):
        raise ValueError("Expected a repository-relative POSIX path")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ValueError(f"Path escapes the SDK: {relative}")
    return path


def source_only(paths):
    return {
        path for path in paths
        if not path.startswith(".github/otzaria-sdk/") and path != WORKFLOW
    }


def verify(root=ROOT):
    manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    if manifest.get("schemaVersion") != 1:
        raise ValueError("Unsupported SDK provenance schema")
    base = manifest["base"]
    base_sha = base["frameworkRevision"]
    source_sha = manifest["frameworkSourceCommit"]
    for sha in (base_sha, source_sha, base["engineArtifactRevision"]):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("SDK revisions must be full commit hashes")
    head = git("rev-parse", "HEAD", root=root)
    git("merge-base", "--is-ancestor", base_sha, head, root=root)
    git("merge-base", "--is-ancestor", source_sha, head, root=root)
    if source_only(git("diff", "--name-only", source_sha, head, root=root).splitlines()):
        raise ValueError("The declared source commit does not contain all SDK source changes")
    if git("rev-parse", f"refs/tags/{base['flutterVersion']}^{{commit}}", root=root) != base_sha:
        raise ValueError("The official release tag does not match the pinned base")
    if git("diff", "--name-only", "HEAD", root=root):
        raise ValueError("Tracked SDK files have uncommitted changes")
    engine_path = "bin/internal/engine.version"
    if (root / engine_path).read_text(encoding="utf-8").strip() != base["engineArtifactRevision"]:
        raise ValueError("The SDK does not use the pinned official engine artifacts")

    expected_paths = {entry["path"] for entry in manifest["files"]}
    if not expected_paths or any(not path.startswith("packages/flutter/") or not path.endswith(".dart") for path in expected_paths):
        raise ValueError("Framework patches may only change Flutter framework Dart source and tests")
    changed_paths = set(git("diff", "--name-only", base_sha, head, root=root).splitlines())
    if source_only(changed_paths) != expected_paths:
        raise ValueError("The SDK source changes do not match the provenance file list")
    for entry in manifest["files"]:
        path = checked_path(root, entry["path"])
        base_entry = git("ls-tree", base_sha, "--", entry["path"], root=root)
        base_blob = base_entry.split()[2] if base_entry else None
        if base_blob != entry.get("baseGitBlob"):
            raise ValueError(f"SDK base Git blob mismatch: {entry['path']}")
        if digest(path) != entry["sha256"]:
            raise ValueError(f"SDK source SHA-256 mismatch: {entry['path']}")
        if git("rev-parse", f"HEAD:{entry['path']}", root=root) != entry["patchedGitBlob"]:
            raise ValueError(f"SDK source Git blob mismatch: {entry['path']}")

    # Replay into a private index; the checked-out SDK and its normal index stay intact.
    with tempfile.TemporaryDirectory(prefix="otzaria-sdk-index-") as temporary:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index")}
        git("read-tree", base_sha, root=root, env=env)
        for order, patch in enumerate(manifest["patches"], start=1):
            if patch["order"] != order:
                raise ValueError("The SDK patch queue is not in sequential order")
            path = checked_path(root / MANIFEST.parent, patch["file"])
            if digest(path) != patch["sha256"]:
                raise ValueError(f"SDK patch SHA-256 mismatch: {patch['file']}")
            git("apply", "--cached", "--whitespace=error-all", str(path), root=root, env=env)
        replayed_tree = git("write-tree", root=root, env=env)
        remaining = source_only(git("diff", "--name-only", replayed_tree, head, root=root).splitlines())
        if remaining:
            raise ValueError(f"SDK source does not equal the patch replay: {sorted(remaining)}")
    return {"frameworkRevision": head, "replayedSourceTree": replayed_tree, "base": base}


def flutter(root, *arguments):
    binary = root / "bin" / ("flutter.bat" if os.name == "nt" else "flutter")
    return run([binary, *arguments], root=root, env={**os.environ, "CI": "true"})


def sdk_version(root, evidence):
    raw = flutter(root, "--version", "--machine")
    version = json.loads(raw[raw.index("{"):])
    if version["frameworkRevision"] != evidence["frameworkRevision"]:
        raise ValueError("Flutter reports a different framework than the checked-out source")
    if version["engineRevision"] != evidence["base"]["engineArtifactRevision"]:
        raise ValueError("Flutter reports a different engine artifact revision")
    if version["dartSdkVersion"].split()[0] != evidence["base"]["dartSdkVersion"]:
        raise ValueError("Flutter reports an unexpected Dart SDK")
    return version


def require_pristine_source(root, output, phase):
    changed = git("diff", "--name-only", "HEAD", root=root).splitlines()
    if not changed:
        return
    (output / f"source-changes-{phase}.patch").write_text(
        run(["git", "diff", "--no-ext-diff", "HEAD"], root=root), encoding="utf-8",
    )
    (output / f"source-changes-{phase}.json").write_text(
        json.dumps({"phase": phase, "files": changed}, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps({"phase": phase, "unexpectedTrackedChanges": changed}), flush=True)
    raise ValueError(f"SDK source or locked dependencies changed during {phase}")


def test_framework(root, output, evidence):
    manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    suite = manifest["requiredFrameworkTests"]
    directory = checked_path(root, suite["workingDirectory"])
    command = suite["command"]
    if command[:2] != ["../../bin/flutter", "test"] or "--reporter=json" not in command:
        raise ValueError("Expected the complete, machine-readable Flutter framework test command")
    if set(command[2:]) != REQUIRED_TEST_FILES | {"--concurrency=2", "--reporter=json"}:
        raise ValueError("The SDK gate must run every affected framework file without test filters")
    evidence["sdkVersion"] = sdk_version(root, evidence)
    require_pristine_source(root, output, "bootstrap")
    flutter(root, "pub", "get", "--enforce-lockfile")
    require_pristine_source(root, output, "locked-pub-get")
    binary = root / "bin" / ("flutter.bat" if os.name == "nt" else "flutter")
    log = output / "framework-tests.jsonl"
    with log.open("w", encoding="utf-8") as stream:
        result = subprocess.run(
            [str(binary), *command[1:], "--no-pub"], cwd=directory,
            env={**os.environ, "CI": "true"}, text=True, encoding="utf-8",
            stdout=stream, stderr=subprocess.STDOUT,
        )
    events = []
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass  # Flutter bootstrap diagnostics precede the machine reporter.
    completed = [event for event in events if event.get("type") == "done"]
    failures = [event for event in events if event.get("type") == "testDone" and event.get("result") != "success" and not event.get("skipped")]
    suites = {Path(event["suite"]["path"]).resolve() for event in events if event.get("type") == "suite"}
    missing = sorted(name for name in REQUIRED_TEST_FILES if (directory / name).resolve() not in suites)
    evidence["tests"] = {
        "command": [*command, "--no-pub"], "exitCode": result.returncode,
        "testCompletions": sum(event.get("type") == "testDone" for event in events),
        "failures": failures, "done": completed, "missingSuites": missing,
    }
    (output / "framework-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    if result.returncode or not completed or not completed[-1].get("success") or failures or missing or not evidence["tests"]["testCompletions"]:
        raise RuntimeError("Framework tests did not complete successfully; see framework-tests.jsonl")
    require_pristine_source(root, output, "framework-tests")


def verify_archive_git_config(root):
    if not (root / ".git").is_dir() or (root / ".git/objects/info/alternates").exists():
        raise ValueError("A portable SDK needs its own Git objects")
    config = git("config", "--local", "--list", root=root)
    if re.search(r"(?im)^.*(?:extraheader|credential).*?=", config):
        raise ValueError("The SDK Git configuration still contains authentication settings")
    origin = git("remote", "get-url", "origin", root=root)
    if origin not in ("https://github.com/palmoni5/flutter", "https://github.com/palmoni5/flutter.git"):
        raise ValueError("Expected the credential-free palmoni5 Flutter origin")


def configure_windows_checkout(root):
    # The runner's global configuration does not travel with the SDK ZIP.
    for key, value in WINDOWS_CHECKOUT_CONFIG.items():
        git("config", "--local", key, value, root=root)


def verify_windows_checkout(root):
    config = dict(
        line.split("=", 1)
        for line in git("config", "--local", "--list", root=root).splitlines()
        if "=" in line
    )
    for key, expected in WINDOWS_CHECKOUT_CONFIG.items():
        if config.get(key) != expected:
            raise ValueError(f"The portable Windows SDK needs local {key}={expected}")

    links = []
    tree = subprocess.check_output(["git", "ls-tree", "-r", "-z", "HEAD"], cwd=root)
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        metadata, relative_bytes = entry.split(b"\t", 1)
        mode, kind, blob = metadata.decode("ascii").split()
        if mode != "120000":
            continue
        relative = relative_bytes.decode("utf-8")
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Tracked symlink must be a regular Windows Git file: {relative}")
        path = checked_path(root, relative)
        expected = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=root)
        if path.read_bytes() != expected:
            raise ValueError(f"Tracked symlink bytes do not match its Git blob: {relative}")
        links.append({"path": relative, "mode": mode, "gitBlob": blob, "sha256": digest(path)})
    return {
        "localGitConfiguration": WINDOWS_CHECKOUT_CONFIG.copy(),
        "symlinkPolicy": "Windows Git core.symlinks=false: tracked mode 120000 entries are regular files containing their exact Git target bytes; targets are not dereferenced.",
        "trackedSymlinks": links,
    }


def write_sdk_archive(root, archive):
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as package:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if ".dart_tool" in relative.parts or "__pycache__" in relative.parts:
                continue
            if path.is_symlink():
                raise ValueError(f"Unexpected symlink in the Windows SDK: {relative}")
            if path.is_file():
                package.write(path, Path("flutter") / relative)


def package_windows(root, output, arch, evidence):
    if os.name != "nt":
        raise ValueError("Windows SDK packages must be built on Windows")
    configure_windows_checkout(root)
    evidence["sdkVersion"] = sdk_version(root, evidence)
    dart = root / "bin/cache/dart-sdk/bin/dart.exe"
    dart_version = subprocess.check_output([str(dart), "--version"], cwd=root, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    if f'"windows_{arch}"' not in dart_version:
        raise ValueError(f"Expected native Windows {arch} Dart, got {dart_version}")
    flutter(root, "precache", "--windows")
    with tempfile.TemporaryDirectory(prefix="otzaria-sdk-smoke-") as temporary:
        app = Path(temporary) / "sdk_smoke"
        flutter(root, "create", "--platforms=windows", "--project-name=sdk_smoke", str(app))
        binary = root / "bin/flutter.bat"
        run([binary, "build", "windows", "--release", "--no-pub"], root=app, env={**os.environ, "CI": "true"}, capture=False)
        executable = app / f"build/windows/{arch}/runner/Release/sdk_smoke.exe"
        if not executable.is_file():
            raise ValueError("The SDK smoke build did not produce the expected native executable")
        evidence["smokeBuild"] = {"architecture": arch, "mode": "release", "sha256": digest(executable)}

    # Checkout credentials must never become part of a portable SDK archive.
    verify_archive_git_config(root)
    evidence["windowsCheckout"] = verify_windows_checkout(root)
    require_pristine_source(root, output, "windows-package")
    evidence["nativeEngine"] = "official-3.50.1; custom Windows engine is a separate validated artifact"
    archive = output / f"flutter-otzaria-3.50.1-windows-{arch}.zip"
    write_sdk_archive(root, archive)
    evidence["archive"] = {"file": archive.name, "sha256": digest(archive), "bytes": archive.stat().st_size}
    (output / f"sdk-evidence-windows-{arch}.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    (output / f"{archive.name}.sha256").write_text(f"{evidence['archive']['sha256']}  {archive.name}\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["verify", "test", "package"])
    parser.add_argument("--arch", choices=["x64", "arm64"])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    evidence = verify()
    (args.out / "source-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    if args.command == "test":
        test_framework(ROOT, args.out, evidence)
    elif args.command == "package":
        if args.arch is None:
            parser.error("package requires --arch")
        package_windows(ROOT, args.out, args.arch, evidence)
    print(json.dumps({"command": args.command, "source": evidence["frameworkRevision"], "status": "passed"}))


if __name__ == "__main__":
    main()
