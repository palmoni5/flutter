import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

import build_sdk as sdk


class SourceGuards(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sdk-guard-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "SDK guard test")
        self.git("config", "user.email", "sdk-guard@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", "https://github.com/palmoni5/flutter.git")
        self.write(".gitattributes", "*.dart text\n")
        self.source = self.write("packages/flutter/lib/sample.dart", "final value = 1;\n")
        self.write("bin/internal/engine.version", "4" * 40 + "\n")
        self.base = self.commit("base")
        self.git("tag", "3.50.1")
        self.source.write_text("final value = 2;\n", encoding="utf-8")
        self.source_commit = self.commit("framework fix")
        patch = sdk.run(["git", "diff", self.base, self.source_commit], root=self.root)
        self.patch = self.write(".github/otzaria-sdk/patches/001.patch", patch)
        self.manifest = {
            "schemaVersion": 1,
            "base": {"frameworkRevision": self.base, "flutterVersion": "3.50.1", "engineArtifactRevision": "4" * 40},
            "frameworkSourceCommit": self.source_commit,
            "files": [{
                "path": "packages/flutter/lib/sample.dart",
                "baseGitBlob": self.git("rev-parse", f"{self.base}:packages/flutter/lib/sample.dart"),
                "sha256": sdk.digest(self.source),
                "patchedGitBlob": self.git("rev-parse", "HEAD:packages/flutter/lib/sample.dart"),
            }],
            "patches": [{"order": 1, "file": "patches/001.patch", "sha256": sdk.digest(self.patch)}],
        }
        self.save_manifest()
        self.commit("provenance")

    def git(self, *args):
        return sdk.git(*args, root=self.root)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def save_manifest(self):
        self.write(str(sdk.MANIFEST), json.dumps(self.manifest))

    def test_real_git_replay_preserves_the_normal_index_and_checkout(self):
        before = (self.git("write-tree"), self.git("rev-parse", "HEAD"))
        result = sdk.verify(self.root)
        self.assertEqual(result["frameworkRevision"], before[1])
        self.assertEqual(before, (self.git("write-tree"), self.git("rev-parse", "HEAD")))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_modified_patch_bytes_are_rejected(self):
        self.patch.write_text(self.patch.read_text() + "\n", encoding="utf-8")
        self.commit("change patch without revalidation")
        with self.assertRaisesRegex(ValueError, "patch SHA-256"):
            sdk.verify(self.root)

    def test_a_new_native_change_is_not_hidden_by_valid_framework_patches(self):
        self.write("engine/src/new.cc", "int native_change;\n")
        self.manifest["frameworkSourceCommit"] = self.commit("unreviewed engine change")
        self.save_manifest()
        self.commit("record source")
        with self.assertRaisesRegex(ValueError, "source changes do not match"):
            sdk.verify(self.root)

    def test_updated_source_and_hashes_still_require_the_patch_queue(self):
        self.source.write_text("final value = 3;\n", encoding="utf-8")
        self.manifest["frameworkSourceCommit"] = self.commit("unrecorded fix")
        self.manifest["files"][0].update(sha256=sdk.digest(self.source), patchedGitBlob=self.git("rev-parse", "HEAD:packages/flutter/lib/sample.dart"))
        self.save_manifest()
        self.commit("changed manifest")
        with self.assertRaisesRegex(ValueError, "patch replay"):
            sdk.verify(self.root)

    def test_dirty_source_and_moved_base_tag_are_rejected(self):
        self.source.write_text("dirty\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            sdk.verify(self.root)
        self.git("restore", "packages/flutter/lib/sample.dart")
        self.git("tag", "-f", "3.50.1", "HEAD")
        with self.assertRaisesRegex(ValueError, "official release tag"):
            sdk.verify(self.root)

    def test_portable_sdk_rejects_credentials_and_borrowed_git_objects(self):
        sdk.verify_archive_git_config(self.root)
        self.git("config", "http.https://github.com/.extraheader", "fixture-value")
        with self.assertRaisesRegex(ValueError, "authentication"):
            sdk.verify_archive_git_config(self.root)
        self.git("config", "--unset", "http.https://github.com/.extraheader")
        self.write(".git/objects/info/alternates", "/unavailable-objects\n")
        with self.assertRaisesRegex(ValueError, "own Git objects"):
            sdk.verify_archive_git_config(self.root)

    def test_manifest_paths_cannot_escape_the_sdk(self):
        for path in ("../outside", "/absolute", "C:/absolute", "a\\b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                sdk.checked_path(self.root, path)

    def test_text_checkouts_must_keep_the_pinned_source_bytes(self):
        self.git("config", "core.eol", "crlf")
        self.source.unlink()
        self.git("checkout", "HEAD", "--", "packages/flutter/lib/sample.dart")
        self.assertIn(b"\r\n", self.source.read_bytes())
        self.assertEqual(self.git("status", "--porcelain"), "")
        with self.assertRaisesRegex(ValueError, "source SHA-256 mismatch"):
            sdk.verify(self.root)
        self.git("config", "core.eol", "lf")
        self.source.unlink()
        self.git("checkout", "HEAD", "--", "packages/flutter/lib/sample.dart")
        self.assertNotIn(b"\r\n", self.source.read_bytes())
        sdk.verify(self.root)

    def add_tracked_windows_links(self):
        links = {
            "file-link": "packages/flutter/lib/sample.dart",
            "directory-link": "packages/flutter",
        }
        self.git("config", "--local", "core.symlinks", "false")
        for name, target in links.items():
            blob = subprocess.check_output(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=self.root, input=target.encode("utf-8"),
            ).decode("ascii").strip()
            self.git("update-index", "--add", "--cacheinfo", f"120000,{blob},{name}")
        self.git("commit", "-qm", "tracked file and directory links")
        self.git("checkout-index", "--force", "--", *links)
        return links

    def test_windows_zip_preserves_git_links_and_local_checkout_policy(self):
        links = self.add_tracked_windows_links()
        sdk.configure_windows_checkout(self.root)
        evidence = sdk.verify_windows_checkout(self.root)
        self.assertEqual({entry["path"] for entry in evidence["trackedSymlinks"]}, set(links))
        for entry in evidence["trackedSymlinks"]:
            self.assertEqual(entry["gitBlob"], self.git("rev-parse", f"HEAD:{entry['path']}"))
            self.assertEqual(entry["sha256"], sdk.digest(self.root / entry["path"]))

        with tempfile.TemporaryDirectory(prefix="sdk-zip-roundtrip-") as temporary:
            directory = Path(temporary)
            archive = directory / "sdk.zip"
            sdk.write_sdk_archive(self.root, archive)
            with zipfile.ZipFile(archive) as package:
                package.extractall(directory / "extracted")
            extracted = directory / "extracted/flutter"
            global_config = directory / "user.gitconfig"
            global_config.write_text(
                "[core]\nsymlinks = true\nautocrlf = true\neol = crlf\n", encoding="utf-8",
            )
            user_env = {**os.environ, "GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1"}
            self.assertEqual(sdk.git("status", "--porcelain", root=extracted, env=user_env), "")
            self.assertEqual(sdk.git("rev-parse", "HEAD", root=extracted), self.git("rev-parse", "HEAD"))
            for name, target in links.items():
                path = extracted / name
                self.assertFalse(path.is_symlink())
                self.assertEqual(path.read_bytes(), target.encode("utf-8"))
                path.unlink()
            source = extracted / "packages/flutter/lib/sample.dart"
            source.unlink()
            sdk.git("checkout", "HEAD", "--", *links, "packages/flutter/lib/sample.dart", root=extracted, env=user_env)
            self.assertEqual(source.read_bytes(), self.source.read_bytes())
            self.assertEqual(sdk.verify_windows_checkout(extracted), evidence)
            self.assertEqual(sdk.git("status", "--porcelain", root=extracted, env=user_env), "")

    def test_windows_link_representation_must_match_the_committed_blob(self):
        self.add_tracked_windows_links()
        sdk.configure_windows_checkout(self.root)
        (self.root / "file-link").write_bytes(b"different-target")
        with self.assertRaisesRegex(ValueError, "do not match its Git blob"):
            sdk.verify_windows_checkout(self.root)

    def test_windows_checkout_policy_must_be_local_to_the_archive(self):
        sdk.configure_windows_checkout(self.root)
        for key in sdk.WINDOWS_CHECKOUT_CONFIG:
            with self.subTest(key=key):
                self.git("config", "--local", "--unset", key)
                with self.assertRaisesRegex(ValueError, "needs local"):
                    sdk.verify_windows_checkout(self.root)
                sdk.configure_windows_checkout(self.root)

    def test_windows_archive_rejects_real_file_directory_and_dangling_links(self):
        with tempfile.TemporaryDirectory(prefix="sdk-unexpected-links-") as temporary:
            for target, is_directory in ((self.source, False), (self.source.parent, True), (self.root / "missing", False)):
                with self.subTest(target=target):
                    link = self.root / "unexpected-link"
                    link.symlink_to(target, target_is_directory=is_directory)
                    try:
                        with self.assertRaisesRegex(ValueError, "Unexpected symlink"):
                            sdk.write_sdk_archive(self.root, Path(temporary) / "sdk.zip")
                    finally:
                        link.unlink()


if __name__ == "__main__":
    unittest.main()
