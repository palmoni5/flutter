import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "extract_sdk_evidence.py"
spec = importlib.util.spec_from_file_location("sdk_evidence", SCRIPT)
sdk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sdk)

CONFIG = b'''[core]
    autocrlf = false
    eol = lf
    symlinks = false
[remote "origin"]
    url = https://github.com/palmoni5/flutter.git
'''
LINK_BYTES = {
    ".claude/skills": b"../.agents/skills",
    "engine/src/flutter/lib/web_ui/test/ui/paragraph_performance_test.dart": b"../webparagraph/paragraph_performance_test.dart",
}


def dart_pe(arch):
    data = bytearray(134)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 60, 128)
    data[128:132] = b"PE\0\0"
    struct.pack_into("<H", data, 132, sdk.PE_MACHINES[arch])
    return bytes(data)


class SdkEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sdk-evidence-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.artifact = self.root / "artifact"
        self.artifact.mkdir()
        self.output = self.root / "small-evidence"
        self.fixture()

    def fixture(self, arch="x64"):
        self.arch = arch
        self.archive = self.artifact / f"flutter-otzaria-3.50.1-windows-{arch}.zip"
        self.evidence_path = self.artifact / f"sdk-evidence-windows-{arch}.json"
        self.source = {"frameworkRevision": sdk.SOURCE_REVISION, "replayedSourceTree": sdk.REPLAYED_SOURCE_TREE,
                       "base": copy.deepcopy(sdk.BASE)}
        self.evidence = {**copy.deepcopy(self.source),
            "sdkVersion": {"frameworkVersion": "3.50.2-0.0.pre-7", "frameworkRevision": sdk.SOURCE_REVISION,
                           "engineRevision": sdk.BASE["engineArtifactRevision"], "dartSdkVersion": sdk.BASE["dartSdkVersion"]},
            "smokeBuild": {"architecture": arch, "mode": "release", "sha256": "7" * 64},
            "windowsCheckout": {"localGitConfiguration": sdk.WINDOWS_CONFIG.copy(),
                                "trackedSymlinks": [{"path": path, **record} for path, record in sdk.TRACKED_LINKS.items()]},
            "nativeEngine": "official-3.50.1; custom Windows engine is a separate validated artifact",
        }
        self.members = {
            "flutter/.git/HEAD": (sdk.SOURCE_REVISION + "\n").encode(),
            "flutter/.git/config": CONFIG,
            "flutter/bin/internal/engine.version": (sdk.BASE["engineArtifactRevision"] + "\n").encode(),
            "flutter/bin/cache/dart-sdk/version": (sdk.BASE["dartSdkVersion"] + "\n").encode(),
            "flutter/bin/cache/dart-sdk/bin/dart.exe": dart_pe(arch),
            "flutter/bin/cache/large-unread-cache.bin": b"x" * (2 * 1024 * 1024),
            **{"flutter/" + path: data for path, data in LINK_BYTES.items()},
        }
        self.repack()

    def write_metadata(self):
        self.evidence_path.write_text(json.dumps(self.evidence), encoding="utf-8")
        (self.artifact / "source-evidence.json").write_text(json.dumps(self.source), encoding="utf-8")

    def update_receipt(self):
        self.evidence["archive"] = {"file": self.archive.name, "bytes": self.archive.stat().st_size,
                                    "sha256": sdk.digest(self.archive)}
        self.write_metadata()
        (self.artifact / (self.archive.name + ".sha256")).write_text(
            f'{self.evidence["archive"]["sha256"]}  {self.archive.name}\n', encoding="utf-8")

    def repack(self):
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as package:
            for name, data in self.members.items():
                package.writestr(name, data)
        self.update_receipt()

    def extract(self, output=None, expected_source=sdk.SOURCE_REVISION):
        return sdk.extract(self.artifact, self.arch, expected_source, output or self.output)

    def test_both_architectures_produce_only_small_provenance_without_sdk_changes(self):
        for arch in ("x64", "arm64"):
            with self.subTest(arch=arch):
                self.fixture(arch)
                output = self.root / ("small-" + arch)
                before = {path.name: sdk.digest(path) for path in self.artifact.iterdir()}
                with patch.object(zipfile.ZipFile, "extract", side_effect=AssertionError("Do not extract SDK files")), \
                        patch.object(zipfile.ZipFile, "extractall", side_effect=AssertionError("Do not extract the SDK")):
                    result = self.extract(output)
                self.assertEqual(before, {path.name: sdk.digest(path) for path in self.artifact.iterdir()})
                self.assertEqual(result["status"], "passed")
                self.assertEqual(result["archiveInspection"]["dartArchitecture"]["architecture"], arch)
                self.assertTrue(result["archiveSha256Verified"])
                self.assertFalse(result["smokeBuild"]["executableHashRecomputed"])
                self.assertFalse(result["sdkExtracted"] or result["flutterExecuted"] or result["releaseApproval"])
                self.assertEqual(len(list(output.iterdir())), 4)
                self.assertTrue(all(path.suffix in (".json", ".sha256") for path in output.iterdir()))
                self.assertLess(sum(path.stat().st_size for path in output.iterdir()), 32 * 1024)
                self.assertEqual((output / self.evidence_path.name).read_bytes(), self.evidence_path.read_bytes())

    def test_archive_hash_is_enforced_before_any_zip_member_is_opened(self):
        with self.archive.open("ab") as stream:
            stream.write(b"changed bytes")
        self.evidence["archive"]["bytes"] = self.archive.stat().st_size
        self.write_metadata()
        with patch.object(sdk.zipfile, "ZipFile", side_effect=AssertionError("ZIP opened before hash validation")) as opened:
            with self.assertRaisesRegex(ValueError, "Actual SDK ZIP"):
                self.extract()
        opened.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_preceding_download_receipt_is_preserved_and_tied_to_this_artifact(self):
        self.output.mkdir()
        receipt = {"repository": "palmoni5/flutter", "artifactId": sdk.ARTIFACT_IDS[self.arch],
                   "artifactName": "otzaria-sdk-windows-x64", "originalRunId": sdk.PRODUCER_RUN,
                   "sourceCommit": sdk.SOURCE_REVISION, "digestVerifiedBeforeExtraction": True}
        path = self.output / "download-identity.json"
        raw = json.dumps(receipt, indent=2).encode()
        path.write_bytes(raw)
        result = self.extract()
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(result["downloadReceipt"]["sha256"], hashlib.sha256(raw).hexdigest())
        bad_output = self.root / "wrong-download"
        bad_output.mkdir()
        (bad_output / path.name).write_text(json.dumps({**receipt, "sourceCommit": "0" * 40}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "prior download receipt"):
            self.extract(bad_output)
        self.assertEqual([item.name for item in bad_output.iterdir()], [path.name])

    def test_size_and_checksum_sidecar_cannot_be_disagreed_or_renamed(self):
        self.evidence["archive"]["bytes"] += 1
        self.write_metadata()
        with self.assertRaisesRegex(ValueError, "Actual SDK ZIP"):
            self.extract()
        self.update_receipt()
        sidecar = self.artifact / (self.archive.name + ".sha256")
        for data in ("0" * 64 + "  " + self.archive.name, self.evidence["archive"]["sha256"] + "  another.zip"):
            sidecar.write_text(data, encoding="utf-8")
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "checksum file"):
                self.extract()

    def test_source_revision_replayed_tree_engine_and_dart_are_all_pinned(self):
        mutations = [lambda: self.source.update(frameworkRevision="0" * 40),
                     lambda: self.evidence.update(replayedSourceTree="0" * 40),
                     lambda: self.evidence["sdkVersion"].update(frameworkRevision="0" * 40),
                     lambda: self.evidence["sdkVersion"].update(engineRevision="0" * 40),
                     lambda: self.evidence["sdkVersion"].update(dartSdkVersion="3.14.00"),
                     lambda: self.source["base"].update(engineContentHash="0" * 40)]
        for mutate in mutations:
            self.fixture()
            mutate()
            self.write_metadata()
            with self.assertRaises(ValueError):
                self.extract()
        self.fixture()
        with self.assertRaisesRegex(ValueError, "reviewed SDK source pin"):
            self.extract(expected_source="0" * 40)

    def test_architecture_mode_and_smoke_hash_must_be_present(self):
        for change in ({"architecture": "arm64"}, {"mode": "debug"}, {"sha256": "missing"}):
            self.fixture()
            self.evidence["smokeBuild"].update(change)
            self.write_metadata()
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "smoke-build"):
                self.extract()

    def test_archived_local_git_values_cannot_be_missing_wrong_or_duplicated(self):
        for old, new in ((b"autocrlf = false", b"autocrlf = true"),
                         (b"eol = lf", b"eol = crlf"),
                         (b"symlinks = false", b""),
                         (b"symlinks = false", b"symlinks = true\nsymlinks = false")):
            self.members["flutter/.git/config"] = CONFIG.replace(old, new)
            self.repack()
            with self.subTest(old=old, new=new), self.assertRaisesRegex(ValueError, "local Windows Git"):
                self.extract()

    def test_git_config_parser_ignores_opposing_user_configuration(self):
        user_config = self.root / "user.gitconfig"
        user_config.write_text("[core]\nsymlinks=true\nautocrlf=true\neol=crlf\n", encoding="utf-8")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(user_config), "GIT_CONFIG_COUNT": "1",
                                    "GIT_CONFIG_KEY_0": "core.symlinks", "GIT_CONFIG_VALUE_0": "true"}):
            self.assertEqual(self.extract()["archiveInspection"]["git"]["localConfiguration"], sdk.WINDOWS_CONFIG)

    def test_authentication_external_includes_and_borrowed_git_storage_are_rejected(self):
        for extra in (b"[http]\nextraheader = fixture\n", b"[credential]\nhelper = fixture\n",
                      b"[include]\npath = /foreign/config\n"):
            self.members["flutter/.git/config"] = CONFIG + extra
            self.repack()
            with self.assertRaisesRegex(ValueError, "authentication or external includes"):
                self.extract()
        self.members["flutter/.git/config"] = CONFIG
        self.members["flutter/.git/objects/info/alternates"] = b"/foreign/objects\n"
        self.repack()
        with self.assertRaisesRegex(ValueError, "external Git storage"):
            self.extract()

    def test_loose_and_packed_symbolic_head_are_resolved_without_git_checkout(self):
        reference = "refs/heads/otzaria-sdk/fixture"
        self.members["flutter/.git/HEAD"] = ("ref: " + reference + "\n").encode()
        for packed in (False, True):
            name = "flutter/.git/packed-refs" if packed else "flutter/.git/" + reference
            self.members[name] = (sdk.SOURCE_REVISION + (" " + reference if packed else "") + "\n").encode()
            self.repack()
            result = self.extract(self.root / ("packed" if packed else "loose"))
            self.assertEqual(result["archiveInspection"]["git"]["head"]["revision"], sdk.SOURCE_REVISION)
            del self.members[name]
        self.members["flutter/.git/HEAD"] = b"0" * 40 + b"\n"
        self.repack()
        with self.assertRaisesRegex(ValueError, "Git HEAD"):
            self.extract()

    def test_regular_link_bytes_are_checked_against_pinned_blobs_not_only_evidence(self):
        path = next(iter(LINK_BYTES))
        self.members["flutter/" + path] = b"dereferenced directory contents"
        self.repack()
        with self.assertRaisesRegex(ValueError, "tracked-link bytes"):
            self.extract()
        changed = self.evidence["windowsCheckout"]["trackedSymlinks"][0]
        changed["gitBlob"] = "0" * 40
        changed["sha256"] = "0" * 64
        self.write_metadata()
        with self.assertRaisesRegex(ValueError, "pinned Git blobs"):
            self.extract()

    def test_real_zip_symlinks_and_duplicate_members_are_rejected(self):
        link = zipfile.ZipInfo("flutter/unexpected-link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(self.archive, "a") as package:
            package.writestr(link, b"elsewhere")
        self.update_receipt()
        with self.assertRaisesRegex(ValueError, "actual symlink"):
            self.extract()
        self.repack()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(self.archive, "a") as package:
                package.writestr("flutter/.git/HEAD", sdk.SOURCE_REVISION)
        self.update_receipt()
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.extract()

    def test_archive_contents_must_match_dart_engine_and_native_architecture(self):
        for name, data in (("flutter/bin/internal/engine.version", b"0" * 40),
                           ("flutter/bin/cache/dart-sdk/version", b"3.13.7"),
                           ("flutter/bin/cache/dart-sdk/bin/dart.exe", dart_pe("arm64"))):
            self.fixture()
            self.members[name] = data
            self.repack()
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.extract()

    def test_large_metadata_unsafe_paths_and_output_in_input_are_rejected(self):
        self.members["flutter/.git/config"] = b"x" * (sdk.SMALL_LIMIT + 1)
        self.repack()
        with self.assertRaisesRegex(ValueError, "unexpectedly large"):
            self.extract()
        self.fixture()
        self.members["flutter/../outside"] = b"outside"
        self.repack()
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            self.extract()
        self.fixture()
        with self.assertRaisesRegex(ValueError, "separate"):
            self.extract(self.artifact / "output")

    def test_direct_cli_passes_valid_fixture_and_fails_mismatched_receipt(self):
        command = [sys.executable, str(SCRIPT), "--artifact-dir", str(self.artifact), "--arch", self.arch,
                   "--expected-source", sdk.SOURCE_REVISION, "--output", str(self.output)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "passed")
        self.evidence["archive"]["sha256"] = "0" * 64
        self.write_metadata()
        command[-1] = str(self.root / "failed-output")
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 1)
        self.assertIn("SDK EVIDENCE INVALID", result.stderr)
        self.assertFalse(Path(command[-1]).exists())


if __name__ == "__main__":
    unittest.main()
