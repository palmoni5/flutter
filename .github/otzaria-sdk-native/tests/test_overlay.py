import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile


spec = importlib.util.spec_from_file_location("overlay", Path(__file__).resolve().parents[1] / "overlay.py")
overlay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overlay)


def pe(arch, suffix):
    value = bytearray(134)
    value[:2] = b"MZ"
    struct.pack_into("<I", value, 60, 128)
    value[128:132] = b"PE\0\0"
    struct.pack_into("<H", value, 132, overlay.MACHINES[arch])
    return bytes(value) + suffix


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sdk-overlay-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.counter = 0
        self.fixture()

    def fixture(self, arch="x64"):
        self.counter += 1
        self.arch = arch
        self.sdk = self.root / f"sdk-{arch}-{self.counter}"
        self.sdk.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "SDK overlay fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.write(".gitignore", b"/bin/cache/\n")
        self.write("bin/internal/engine.version", (overlay.ENGINE + "\n").encode())
        self.write("packages/flutter/lib/widgets.dart", b"reviewed framework fixture\n")
        self.git("add", ".")
        self.git("commit", "-qm", "framework fixture")
        self.framework = self.git("rev-parse", "HEAD")
        self.release = self.sdk / f"bin/cache/artifacts/engine/windows-{arch}-release"
        self.record = self.sdk / f"bin/cache/otzaria-native-candidate/{arch}"
        self.write("bin/cache/engine.stamp", b"51379e6df48ea8ee7205623b90fe66491cad8df3\n")
        self.write("bin/cache/windows-sdk.stamp", b"windows artifact cache fixture, not a source SHA\n")
        self.write("bin/cache/dart-sdk.stamp", b"separate Dart cache fixture\n")
        self.write("bin/cache/engine_stamp.json", b'{"content_hash":"fixture-content-hash"}\n')
        self.write("bin/cache/dart-sdk/version", b"3.14.0\n")
        self.write("bin/cache/dart-sdk/bin/dart.exe", pe(arch, b"official dart"))
        self.write("bin/cache/dart-sdk/lib/core/core.dart", b"official dart source\n")
        self.write("bin/cache/artifacts/engine/common/flutter_patched_sdk_product/platform_strong.dill", b"official AOT platform kernel")
        for suffix in ("", "-profile", "-release"):
            self.write(f"bin/cache/artifacts/engine/windows-{arch}{suffix}/flutter_windows.dll", pe(arch, b"official" + suffix.encode()))
        self.write(f"bin/cache/artifacts/engine/windows-{arch}/flutter_tester.exe", b"official host tester")
        self.write(f"bin/cache/artifacts/engine/windows-{arch}/flutter_windows.h", b"official C API")
        self.write(f"bin/cache/artifacts/engine/windows-{arch}/cpp_client_wrapper/include/flutter_engine.h", b"official C++ wrapper")
        self.write(f"bin/cache/artifacts/engine/windows-{arch}-release/gen_snapshot.exe", b"official AOT compiler")
        self.write(f"bin/cache/artifacts/engine/windows-{arch}-release/icudtl.dat", b"official ICU")
        for name in overlay.FILES[1:]:
            self.write(self.release.relative_to(self.sdk) / name, b"official " + name.encode())
        self.stock = {name: (self.release / name).read_bytes() for name in overlay.FILES}
        self.protected = overlay.protected_files(self.sdk, arch)
        self.zip = self.root / f"engine-{arch}-{self.counter}.zip"
        self.custom = {name: (pe(arch, b"custom candidate") if name.endswith(".dll") else b"custom " + name.encode()) for name in overlay.FILES}
        self.provenance = {"schemaVersion": 1, "architecture": arch, "frameworkRevision": self.framework,
            "compatibilityEngineVersion": overlay.ENGINE, "customEngineSourceCommit": overlay.CUSTOM_SOURCE,
            "candidateGateSha256": "a" * 64, "releaseApproval": False,
            "inputArtifacts": {name: {"id": number} for number, name in enumerate(("sdk", "engine", "runtime", "control"), 1)},
            "nativeTestStatus": {"allTestsPassed": False, "requiredTestsPassed": True, "candidateOnly": True}}
        self.repack()

    def write(self, relative, data):
        path = self.sdk / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.sdk, text=True, stderr=subprocess.STDOUT).strip()

    def repack(self):
        with zipfile.ZipFile(self.zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, value in self.custom.items():
                archive.writestr(name, value)
        self.zip_hash = overlay.digest(self.zip)
        self.provenance.update(engineArchiveSha256=self.zip_hash,
                               engineBinarySha256={name: hashlib.sha256(self.custom[name]).hexdigest() for name in overlay.FILES})

    def options(self):
        return {"expected_framework": self.framework, "expected_engine_sha256": self.zip_hash}

    def apply(self):
        return overlay.apply_overlay(self.sdk, self.zip, self.arch, self.provenance, **self.options())

    def verify(self):
        return overlay.verify_overlay(self.sdk, self.arch, **self.options())

    def restore(self):
        return overlay.restore_overlay(self.sdk, self.arch, **self.options())

    def test_both_architectures_replace_only_four_files_and_restore_exact_stock(self):
        for arch in ("x64", "arm64"):
            with self.subTest(arch=arch):
                self.fixture(arch)
                result = self.apply()
                self.assertEqual(result["state"], "active")
                self.assertFalse(result["releaseApproval"])
                self.assertFalse(result["provenance"]["nativeTestStatus"]["allTestsPassed"])
                self.assertEqual(self.verify(), result)
                for name in overlay.FILES:
                    self.assertEqual((self.release / name).read_bytes(), self.custom[name])
                    self.assertEqual((self.record / "baseline" / name).read_bytes(), self.stock[name])
                self.assertEqual(overlay.protected_files(self.sdk, arch), self.protected)
                self.assertEqual(self.git("status", "--porcelain", "--untracked-files=no"), "")
                restored = self.restore()
                self.assertEqual(restored["state"], "restored")
                self.assertEqual({name: (self.release / name).read_bytes() for name in overlay.FILES}, self.stock)
                self.assertEqual(overlay.protected_files(self.sdk, arch), self.protected)
                with self.assertRaisesRegex(ValueError, "state"):
                    self.verify()
                self.assertEqual(self.restore(), restored)
                self.assertEqual(self.apply()["state"], "active")

    def test_production_defaults_reject_the_fixture_source_and_archive(self):
        with self.assertRaisesRegex(ValueError, "pinned composition"):
            overlay.apply_overlay(self.sdk, self.zip, self.arch, self.provenance)
        self.provenance["engineArchiveSha256"] = overlay.ARCHIVE_SHA256[self.arch]
        with self.assertRaisesRegex(ValueError, "immutable SHA256"):
            overlay.apply_overlay(self.sdk, self.zip, self.arch, self.provenance, expected_framework=self.framework)
        self.assertFalse(self.record.exists())

    def test_wrong_source_dirty_source_and_canonical_engine_version_are_rejected(self):
        self.write("packages/flutter/lib/widgets.dart", b"unreviewed source\n")
        with self.assertRaisesRegex(ValueError, "dirty"):
            self.apply()
        self.git("restore", "packages/flutter/lib/widgets.dart")
        self.provenance["frameworkRevision"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "HEAD"):
            overlay.apply_overlay(self.sdk, self.zip, self.arch, self.provenance,
                                  expected_framework="0" * 40, expected_engine_sha256=self.zip_hash)
        self.provenance["frameworkRevision"] = self.framework
        self.write("bin/internal/engine.version", b"0" * 40)
        self.git("add", ".");self.git("commit", "-qm", "wrong compatibility fixture")
        self.framework = self.git("rev-parse", "HEAD");self.provenance["frameworkRevision"] = self.framework
        with self.assertRaisesRegex(ValueError, "engine.version"):
            self.apply()

    def test_wrong_architecture_provenance_and_custom_pe_are_rejected_before_copying(self):
        self.provenance["architecture"] = "arm64"
        with self.assertRaisesRegex(ValueError, "pinned composition"):
            self.apply()
        self.provenance["architecture"] = self.arch
        self.custom[overlay.FILES[0]] = pe("arm64", b"wrong architecture")
        self.repack()
        with self.assertRaisesRegex(ValueError, "PE architecture"):
            self.apply()
        self.assertFalse(self.record.exists())
        self.assertEqual((self.release / overlay.FILES[0]).read_bytes(), self.stock[overlay.FILES[0]])

    def test_archive_inventory_and_binary_receipts_cannot_be_forged(self):
        self.custom["unexpected.exe"] = b"unreviewed"
        self.repack()
        with self.assertRaisesRegex(ValueError, "exactly the four"):
            self.apply()
        del self.custom["unexpected.exe"]
        self.repack()
        self.provenance["engineBinarySha256"][overlay.FILES[0]] = "0" * 64
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            self.apply()
        self.assertFalse(self.record.exists())

    def test_missing_stock_artifact_cannot_be_replaced_without_a_complete_backup(self):
        (self.release / overlay.FILES[-1]).unlink()
        with self.assertRaisesRegex(ValueError, "Missing regular SDK"):
            self.apply()
        self.assertFalse(self.record.exists())

    def test_active_tampering_blocks_verify_and_restore_without_overwriting_it(self):
        self.apply()
        path = self.release / overlay.FILES[0]
        path.write_bytes(b"foreign engine bytes")
        for action in (self.verify, self.restore):
            with self.assertRaisesRegex(ValueError, "Active release artifact"):
                action()
        self.assertEqual(path.read_bytes(), b"foreign engine bytes")

    def test_every_protected_category_and_added_cache_files_are_detected(self):
        self.apply()
        names = ["bin/internal/engine.version", "bin/cache/engine.stamp", "bin/cache/windows-sdk.stamp",
                 "bin/cache/engine_stamp.json", "bin/cache/dart-sdk.stamp", "bin/cache/dart-sdk/bin/dart.exe",
                 f"bin/cache/artifacts/engine/windows-{self.arch}/flutter_windows.h",
                 f"bin/cache/artifacts/engine/windows-{self.arch}/cpp_client_wrapper/include/flutter_engine.h",
                 f"bin/cache/artifacts/engine/windows-{self.arch}/flutter_windows.dll",
                 f"bin/cache/artifacts/engine/windows-{self.arch}-profile/flutter_windows.dll",
                 f"bin/cache/artifacts/engine/windows-{self.arch}/flutter_tester.exe",
                 f"bin/cache/artifacts/engine/windows-{self.arch}-release/gen_snapshot.exe",
                 f"bin/cache/artifacts/engine/windows-{self.arch}-release/icudtl.dat"]
        for name in names:
            with self.subTest(path=name):
                path = self.sdk / name
                original = path.read_bytes()
                path.write_bytes(original + b"modified")
                with self.assertRaises(ValueError):
                    self.verify()
                path.write_bytes(original)
        extra = self.write(f"bin/cache/artifacts/engine/windows-{self.arch}/unexpected.bin", b"new cache input")
        with self.assertRaisesRegex(ValueError, "Protected"):
            self.verify()
        extra.unlink()
        self.verify()

    def test_backup_tampering_and_missing_files_block_restore(self):
        self.apply()
        path = self.record / "baseline" / overlay.FILES[0]
        path.write_bytes(b"changed backup")
        with self.assertRaisesRegex(ValueError, "Stock backup"):
            self.restore()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Missing regular SDK"):
            self.restore()
        self.assertEqual((self.release / overlay.FILES[0]).read_bytes(), self.custom[overlay.FILES[0]])

    def test_changed_manifest_cannot_claim_release_approval_or_another_source(self):
        self.apply()
        path = self.record / "manifest.json"
        original = json.loads(path.read_text())
        for mutation in (lambda item: item.update(releaseApproval=True),
                         lambda item: item["provenance"].update(customEngineSourceCommit="0" * 40)):
            changed = copy.deepcopy(original);mutation(changed);path.write_text(json.dumps(changed))
            with self.assertRaises(ValueError):
                self.verify()

    def test_a_failed_partial_apply_rolls_back_already_replaced_files(self):
        original_replace = overlay.os.replace
        def fail_second(source, destination):
            if Path(source).parent.name == "new" and Path(source).name == overlay.FILES[1]:
                raise OSError("fixture locked output")
            return original_replace(source, destination)
        with patch.object(overlay.os, "replace", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "locked"):
                self.apply()
        self.assertEqual({name: (self.release / name).read_bytes() for name in overlay.FILES}, self.stock)
        self.assertEqual(json.loads((self.record / "manifest.json").read_text())["state"], "restored")
        self.assertEqual(self.apply()["state"], "active")

    def test_a_failed_restore_keeps_the_previously_verified_custom_set(self):
        self.apply()
        original_replace = overlay.os.replace
        def fail_second(source, destination):
            if Path(source).parent.name == "new" and Path(source).name == overlay.FILES[1]:
                raise OSError("fixture locked restore output")
            return original_replace(source, destination)
        with patch.object(overlay.os, "replace", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "locked"):
                self.restore()
        self.assertEqual({name: (self.release / name).read_bytes() for name in overlay.FILES}, self.custom)
        self.assertEqual(self.verify()["state"], "active")


if __name__ == "__main__":
    unittest.main()
