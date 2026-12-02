import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("source_archive_assembly", ROOT / "assemble.py")
assemble = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    spec.loader.exec_module(assemble)

# Exact bytes of reviewed Git blob f3ad2e285852e359f8d5ea42f07b2a4f38480565.
FIXTURE_BYTES = b'''{
    "configVersion": 2,
    "packages": [
        {
            "name": "flutter_frontend_fixtures",
            "rootUri": "../",
            "packageUri": "lib",
            "languageVersion": "2.12"
          }
    ]
}
'''


class SourceArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sdk-source-archive-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.counter = 0
        self.fixture()

    def fixture(self):
        self.counter += 1
        self.sdk = self.root / f"sdk-{self.counter}"
        self.sdk.mkdir()
        self.evidence = self.root / f"evidence-{self.counter}"
        self.git("init", "-q")
        self.git("config", "user.name", "SDK source fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.filemode", "false")
        self.git("config", "commit.gpgsign", "false")
        self.write(".gitignore", b".dart_tool/\n__pycache__/\n")
        self.other = self.write("README.md", b"reviewed framework source\n")
        self.target = self.write(assemble.OMITTED_FIXTURE, FIXTURE_BYTES)
        self.git("add", ".gitignore", "README.md")
        self.git("add", "-f", assemble.OMITTED_FIXTURE)
        self.git("commit", "-qm", "reviewed source fixture")
        self.head = self.git("rev-parse", "HEAD").decode("ascii").strip()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.sdk), *args], stderr=subprocess.STDOUT)

    def write(self, relative, data):
        path = self.sdk / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def reconstruct(self):
        # Only the commit identity changes for this real Git fixture; the
        # production path, exact source bytes, Git blob and size stay pinned.
        with patch.object(assemble.gates, "FRAMEWORK", self.head):
            return assemble.reconstruct_omitted_fixture(self.sdk, self.evidence)

    def receipt(self):
        return json.loads((self.evidence / "source-reconstruction.json").read_text(encoding="utf-8"))

    def test_restores_exact_missing_blob_and_accepts_already_pristine_source(self):
        self.target.unlink()
        result = self.reconstruct()
        self.assertEqual(self.target.read_bytes(), FIXTURE_BYTES)
        self.assertEqual(result["beforeGitStatus"], [f" D {assemble.OMITTED_FIXTURE}"])
        self.assertEqual(result["afterGitStatus"], [])
        self.assertTrue(result["complete"])
        self.assertTrue(result["reconstructed"])
        self.assertEqual(result["fixture"], {
            "gitBlob": "f3ad2e285852e359f8d5ea42f07b2a4f38480565", "bytes": 224,
            "sha256": "482fd5657f9251be93831abde6273440bc3fcef68ccd945992d6e0bedff1993c",
        })
        self.assertEqual(self.receipt(), result)
        repeated = self.reconstruct()
        self.assertTrue(repeated["complete"])
        self.assertFalse(repeated["reconstructed"])
        self.assertEqual(repeated["beforeGitStatus"], [])
        self.assertEqual(self.target.read_bytes(), FIXTURE_BYTES)

    def test_refuses_other_modified_deleted_staged_or_untracked_source(self):
        for change in ("modified", "deleted", "staged", "untracked"):
            with self.subTest(change=change):
                self.fixture()
                self.target.unlink()
                if change == "deleted":
                    self.other.unlink()
                elif change == "untracked":
                    self.write("unexpected.txt", b"unreviewed source\n")
                else:
                    self.other.write_bytes(b"unreviewed source\n")
                    if change == "staged":
                        self.git("add", "README.md")
                before = assemble.source_status(self.sdk)
                with self.assertRaisesRegex(ValueError, "refuses other SDK changes"):
                    self.reconstruct()
                self.assertFalse(self.target.exists())
                self.assertEqual(assemble.source_status(self.sdk), before)
                self.assertEqual(self.receipt()["beforeGitStatus"], before)
                self.assertEqual(self.receipt()["afterGitStatus"], before)
                self.assertFalse(self.receipt()["complete"])

    def test_refuses_existing_different_fixture_without_overwriting_it(self):
        self.target.write_bytes(b"different fixture\n")
        with self.assertRaisesRegex(ValueError, "refuses other SDK changes"):
            self.reconstruct()
        self.assertEqual(self.target.read_bytes(), b"different fixture\n")
        self.assertFalse(self.receipt()["reconstructed"])

    def test_refuses_clean_source_with_a_different_fixture_blob(self):
        self.target.write_bytes(b"different committed fixture\n")
        self.git("add", "-f", assemble.OMITTED_FIXTURE)
        self.git("commit", "-qm", "different source blob")
        self.head = self.git("rev-parse", "HEAD").decode("ascii").strip()
        self.assertEqual(assemble.source_status(self.sdk), [])
        with self.assertRaisesRegex(ValueError, "reviewed Git blob and mode"):
            self.reconstruct()
        self.assertEqual(self.target.read_bytes(), b"different committed fixture\n")
        self.assertFalse(self.receipt()["complete"])

    def test_production_head_pin_refuses_a_fixture_repository(self):
        self.target.unlink()
        with self.assertRaisesRegex(ValueError, "exact pinned framework HEAD"):
            assemble.reconstruct_omitted_fixture(self.sdk, self.evidence)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.receipt()["frameworkRevision"], self.head)

    def test_archive_keeps_all_tracked_cache_paths_and_excludes_untracked_cache(self):
        self.write("additional/__pycache__/tracked.pyc", b"reviewed tracked fixture\n")
        self.git("add", "-f", "additional/__pycache__/tracked.pyc")
        self.git("commit", "-qm", "tracked cache-directory fixture")
        caches = (".dart_tool/package_config.json", "additional/__pycache__/untracked.pyc",
                  str(Path(assemble.OMITTED_FIXTURE).parent / "generated.json"))
        for relative in caches:
            self.write(relative, b"untracked cache\n")
        tracked = self.git("ls-files", "-z").decode("utf-8").split("\0")[:-1]
        archive = self.root / "sdk.zip"
        assemble.write_archive(self.sdk, archive)
        extracted = self.root / "extracted"
        with zipfile.ZipFile(archive) as package:
            for relative in tracked:
                self.assertEqual(package.read("flutter/" + relative), (self.sdk / relative).read_bytes())
            for relative in caches:
                self.assertNotIn("flutter/" + Path(relative).as_posix(), package.namelist())
            package.extractall(extracted)
        self.assertEqual(assemble.source_status(extracted / "flutter"), [])
        self.assertEqual((extracted / "flutter" / assemble.OMITTED_FIXTURE).read_bytes(), FIXTURE_BYTES)


if __name__ == "__main__":
    unittest.main()
