#!/usr/bin/env python3
"""Verify a pinned SDK artifact and retain small evidence without extracting the SDK."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile


SOURCE_REVISION = "2289e3eb80a5dfcbaa0ee47b55e5d7cb22053626"
REPLAYED_SOURCE_TREE = "2c6be9b85410a74ce063d2d0f97d95b00ba286ff"
BASE = {
    "flutterVersion": "3.50.1",
    "frameworkRevision": "ae9b586f34a8443573f82ef57c3bf914a908cbf7",
    "engineArtifactRevision": "4d35714800b9266b6693a58e1225ecd7e9e45ed7",
    "engineGitRevision": "4d35714800b9266b6693a58e1225ecd7e9e45ed7",
    "engineContentHash": "51379e6df48ea8ee7205623b90fe66491cad8df3",
    "dartSdkVersion": "3.14.0",
}
WINDOWS_CONFIG = {"core.autocrlf": "false", "core.eol": "lf", "core.symlinks": "false"}
# Git blob IDs were read at SOURCE_REVISION, rather than trusted from the artifact.
TRACKED_LINKS = {
    ".claude/skills": {
        "mode": "120000", "gitBlob": "2b7a412b8fa0fb7e985b0793321bd4e698f2b6cd",
        "sha256": "3c74c93317f015d16370349a76529b6f8332c808bdd589e7640eeba6a1b1b874",
    },
    "engine/src/flutter/lib/web_ui/test/ui/paragraph_performance_test.dart": {
        "mode": "120000", "gitBlob": "5b24b2e4aae0bb890f5622a65dfd78507a44a151",
        "sha256": "fdb24d39c69f53dc4acb7cbd294adefb570ec09ddc7a2b18f5533f87dc6c646c",
    },
}
SMALL_LIMIT = 256 * 1024
PE_MACHINES = {"x64": 0x8664, "arm64": 0xAA64}
ARTIFACT_IDS = {"x64": 15543954776, "arm64": 15543964829}
PRODUCER_RUN = 46756710289


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def small_file(path):
    require(path.is_file() and not path.is_symlink(), "Missing regular SDK evidence file")
    require(path.stat().st_size <= SMALL_LIMIT, "SDK evidence file is unexpectedly large")
    return path.read_bytes()


def checked_json(data):
    value = json.loads(data.decode("utf-8-sig"))
    require(isinstance(value, dict), "Expected an SDK evidence object")
    return value


def verify_metadata(evidence, source, arch, expected_source):
    require(expected_source == SOURCE_REVISION, "This extractor requires the reviewed SDK source pin")
    expected = {"frameworkRevision": expected_source, "replayedSourceTree": REPLAYED_SOURCE_TREE, "base": BASE}
    require(source == expected and all(evidence.get(key) == value for key, value in expected.items()),
            "SDK source evidence differs from the pinned source, replayed tree or base")
    version = evidence.get("sdkVersion", {})
    require(isinstance(version, dict) and version.get("frameworkRevision") == expected_source
            and version.get("engineRevision") == BASE["engineArtifactRevision"]
            and version.get("dartSdkVersion") == BASE["dartSdkVersion"], "Measured SDK identity differs from the pins")
    require(isinstance(version.get("frameworkVersion"), str)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?", version["frameworkVersion"]),
            "Missing measured Flutter version label")
    smoke = evidence.get("smokeBuild", {})
    require(isinstance(smoke, dict) and smoke.get("architecture") == arch and smoke.get("mode") == "release"
            and isinstance(smoke.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", smoke["sha256"]),
            "Missing matching release smoke-build receipt and hash")
    checkout = evidence.get("windowsCheckout", {})
    require(isinstance(checkout, dict) and checkout.get("localGitConfiguration") == WINDOWS_CONFIG,
            "Missing portable Windows Git configuration evidence")
    links = checkout.get("trackedSymlinks")
    expected_links = [{"path": path, **record} for path, record in TRACKED_LINKS.items()]
    require(isinstance(links, list) and len(links) == len(expected_links)
            and all(link in links for link in expected_links), "Tracked-link evidence differs from the pinned Git blobs")
    require(evidence.get("nativeEngine") == "official-3.50.1; custom Windows engine is a separate validated artifact",
            "The SDK evidence must identify its official native engine")


def member_index(package):
    result = {}
    for info in package.infolist():
        name = info.filename
        path = PurePosixPath(name)
        require(name.startswith("flutter/") and "\\" not in name and ":" not in name
                and ".." not in path.parts and not path.is_absolute(), "Unsafe SDK ZIP member path")
        require(name not in result, "Duplicate SDK ZIP member")
        require(stat.S_IFMT(info.external_attr >> 16) != stat.S_IFLNK, "SDK ZIP contains an actual symlink")
        result[name] = info
    return result


def member(package, members, path, limit=SMALL_LIMIT):
    info = members.get("flutter/" + path)
    require(info is not None and not info.is_dir(), "Required SDK ZIP member is missing")
    require(stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG), "SDK ZIP member is not a regular file")
    require(info.file_size <= limit, "SDK metadata member is unexpectedly large")
    return package.read(info)


def verify_git_config(data):
    # Parse just these bytes with Git itself, without includes, user configuration,
    # or a checked-out repository. The original ZIP and SDK are never written.
    with tempfile.TemporaryDirectory(prefix="sdk-config-evidence-") as temporary:
        path = Path(temporary) / "config"
        path.write_bytes(data)
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(["git", "config", "--no-includes", "--file", str(path), "--null", "--list"],
                                cwd=temporary, env=env, capture_output=True, timeout=20)
    require(result.returncode == 0, "Invalid archived Git configuration")
    entries = {}
    for entry in result.stdout.decode("utf-8").split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            entries.setdefault(key.lower(), []).append(value)
    require(not any("extraheader" in key or "credential" in key or key.startswith(("include.", "includeif."))
                    for key in entries), "Archived Git configuration contains authentication or external includes")
    for key, expected in WINDOWS_CONFIG.items():
        require(entries.get(key) == [expected], "Archived local Windows Git configuration differs from the evidence")
    origin = entries.get("remote.origin.url", [])
    require(len(origin) == 1 and origin[0] in ("https://github.com/palmoni5/flutter", "https://github.com/palmoni5/flutter.git"),
            "Archived Git origin is not the credential-free SDK repository")
    return {"localConfiguration": WINDOWS_CONFIG.copy(), "origin": origin[0], "configSha256": sha256(data)}


def verify_git_head(package, members, expected_source):
    head = member(package, members, ".git/HEAD").decode("ascii").strip()
    reference = None
    if head.startswith("ref: "):
        reference = head[5:]
        require(re.fullmatch(r"refs/[0-9A-Za-z._/-]+", reference) and ".." not in reference.split("/"),
                "Invalid archived symbolic Git HEAD")
        loose = ".git/" + reference
        if "flutter/" + loose in members:
            head = member(package, members, loose).decode("ascii").strip()
        else:
            refs = member(package, members, ".git/packed-refs").decode("ascii").splitlines()
            matches = [line.split(" ", 1)[0] for line in refs if line.endswith(" " + reference)]
            require(len(matches) == 1, "Archived Git HEAD reference is missing or ambiguous")
            head = matches[0]
    require(head == expected_source, "Archived Git HEAD differs from the pinned SDK source")
    return {"revision": head, "reference": reference, "method": "archived HEAD and loose or packed ref bytes"}


def dart_pe_architecture(package, members, arch):
    info = members.get("flutter/bin/cache/dart-sdk/bin/dart.exe")
    require(info is not None and not info.is_dir(), "The archived native Dart executable is missing")
    with package.open(info) as stream:
        dos = stream.read(64)
        require(len(dos) == 64 and dos[:2] == b"MZ", "The archived Dart executable lacks a DOS header")
        offset = struct.unpack_from("<I", dos, 60)[0]
        require(64 <= offset <= SMALL_LIMIT, "The archived Dart PE header offset is invalid")
        stream.seek(offset)
        pe = stream.read(6)
    require(len(pe) == 6 and pe[:4] == b"PE\0\0", "The archived Dart executable lacks a PE header")
    machine = struct.unpack_from("<H", pe, 4)[0]
    require(machine == PE_MACHINES[arch], "The archived Dart PE architecture differs from the artifact")
    return {"architecture": arch, "peMachine": f"0x{machine:04x}", "method": "archived dart.exe PE header"}


def inspect_archive(archive, arch, expected_source):
    with zipfile.ZipFile(archive) as package:
        members = member_index(package)
        require(not any("flutter/" + path in members for path in (".git/objects/info/alternates", ".git/commondir")),
                "The archived SDK borrows external Git storage")
        config = verify_git_config(member(package, members, ".git/config"))
        head = verify_git_head(package, members, expected_source)
        require(member(package, members, "bin/internal/engine.version").decode("ascii").strip() == BASE["engineArtifactRevision"],
                "The archived engine.version differs from the pinned engine")
        require(member(package, members, "bin/cache/dart-sdk/version").decode("ascii").strip() == BASE["dartSdkVersion"],
                "The archived Dart version differs from the pin")
        architecture = dart_pe_architecture(package, members, arch)
        links = []
        for path, expected in TRACKED_LINKS.items():
            data = member(package, members, path)
            blob = hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()
            require(blob == expected["gitBlob"] and sha256(data) == expected["sha256"],
                    "Archived tracked-link bytes differ from the pinned Git blob")
            links.append({"path": path, **expected, "bytes": len(data), "zipRepresentation": "regular file"})
    return {"git": {**config, "head": head}, "engineRevision": BASE["engineArtifactRevision"],
            "dartVersion": BASE["dartSdkVersion"], "dartArchitecture": architecture, "trackedLinks": links}


def extract(artifact_dir, arch, expected_source, output):
    artifact_dir, output = Path(artifact_dir).resolve(), Path(output).resolve()
    require(arch in PE_MACHINES, "Unsupported SDK architecture")
    require(not output.is_relative_to(artifact_dir) and not artifact_dir.is_relative_to(output),
            "Small evidence output must be separate from the input artifact directory")
    require(not output.exists() or (output.is_dir() and {path.name for path in output.iterdir()} <= {"download-identity.json"}),
            "Evidence output may contain only the prior download-identity receipt")
    download_receipt = None
    if (output / "download-identity.json").exists():
        download_bytes = small_file(output / "download-identity.json")
        download = checked_json(download_bytes)
        require(download.get("repository") == "palmoni5/flutter" and download.get("artifactId") == ARTIFACT_IDS[arch]
                and download.get("artifactName") == f"otzaria-sdk-windows-{arch}"
                and download.get("originalRunId") == PRODUCER_RUN and download.get("sourceCommit") == expected_source
                and download.get("digestVerifiedBeforeExtraction") is True,
                "The prior download receipt identifies a different SDK artifact or unverified download")
        download_receipt = {"file": "download-identity.json", "sha256": sha256(download_bytes),
                            "artifactId": ARTIFACT_IDS[arch], "originalRunId": PRODUCER_RUN,
                            "scope": "Outer artifact integrity verified by the separate downloader"}
    archive_name = f"flutter-otzaria-3.50.1-windows-{arch}.zip"
    names = (f"sdk-evidence-windows-{arch}.json", "source-evidence.json", archive_name + ".sha256")
    raw = {name: small_file(artifact_dir / name) for name in names}
    evidence, source = checked_json(raw[names[0]]), checked_json(raw[names[1]])
    verify_metadata(evidence, source, arch, expected_source)
    receipt = evidence.get("archive", {})
    require(isinstance(receipt, dict) and receipt.get("file") == archive_name
            and type(receipt.get("bytes")) is int and receipt["bytes"] > 0
            and isinstance(receipt.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"]),
            "Invalid SDK ZIP receipt")
    require(raw[names[2]].decode("utf-8-sig").strip() == f'{receipt["sha256"]}  {archive_name}',
            "SDK ZIP checksum file differs from its evidence")
    archive = artifact_dir / archive_name
    require(archive.is_file() and not archive.is_symlink(), "The SDK ZIP must be a regular file")
    require(archive.stat().st_size == receipt["bytes"] and digest(archive) == receipt["sha256"],
            "Actual SDK ZIP size or SHA256 differs from the evidence")
    # No ZipFile call or SDK member read occurs until the complete ZIP hash passes.
    inspection = inspect_archive(archive, arch, expected_source)
    report = {
        "schemaVersion": 1, "status": "passed", "architecture": arch, "expectedSource": expected_source,
        "replayedSourceTree": REPLAYED_SOURCE_TREE, "archive": receipt, "archiveSha256Verified": True,
        "sdkVersion": evidence["sdkVersion"], "archiveInspection": inspection,
        "smokeBuild": {**evidence["smokeBuild"], "executableHashRecomputed": False,
                       "evidenceScope": "Producer-recorded smoke hash; smoke executable is not included in the SDK artifact"},
        "evidenceFiles": {name: {"bytes": len(data), "sha256": sha256(data)} for name, data in raw.items()},
        "downloadReceipt": download_receipt,
        "sdkExtracted": False, "sdkModified": False, "flutterExecuted": False, "releaseApproval": False,
        "scope": "SDK ZIP integrity and selected archived provenance; not a new framework replay, native test or smoke execution",
    }
    output.mkdir(parents=True, exist_ok=True)
    for name, data in raw.items():
        (output / name).write_bytes(data)
    (output / f"verified-sdk-evidence-{arch}.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--arch", choices=tuple(PE_MACHINES), required=True)
    parser.add_argument("--expected-source", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = extract(args.artifact_dir, args.arch, args.expected_source, args.output)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(f"SDK EVIDENCE INVALID: {error}", file=sys.stderr)
        return 1
    print(json.dumps({key: result[key] for key in ("status", "architecture", "expectedSource", "archiveSha256Verified")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
