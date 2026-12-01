import hashlib
import importlib.util
from pathlib import Path
import stat
import tempfile
import unittest
import urllib.request
import zipfile


INFRA = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("download_artifact", INFRA / "download_artifact.py")
download = importlib.util.module_from_spec(spec)
spec.loader.exec_module(download)


class PinnedArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.archive = self.root / "artifact.zip"
        self.output = self.root / "downloaded"

    def write_zip(self, entries):
        with zipfile.ZipFile(self.archive, "w") as zipped:
            for name, data in entries:
                zipped.writestr(name, data)
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_verified_zip_is_extracted_with_actual_digest_receipt(self):
        digest = self.write_zip([("complete/provenance.json", b"{}"), ("test.xml", b"<testsuites/>" )])
        receipt = download.verify_and_extract(self.archive, self.output, digest)
        self.assertEqual(receipt["sha256"], digest)
        self.assertEqual(receipt["files"], 2)
        self.assertEqual((self.output / "test.xml").read_bytes(), b"<testsuites/>")

    def test_corrupt_outer_bytes_are_rejected_before_any_extraction(self):
        digest = self.write_zip([("complete/provenance.json", b"{}")])
        with self.archive.open("ab") as stream:
            stream.write(b"changed after the pinned artifact digest")
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            download.verify_and_extract(self.archive, self.output, digest)
        self.assertFalse(self.output.exists())

    def test_unsafe_paths_symlinks_and_case_collisions_are_rejected(self):
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entries in (
            [("../outside", b"bad")],
            [("dir\\outside", b"bad")],
            [("C:/outside", b"bad")],
            [(link, b"target")],
            [("same.txt", b"a"), ("SAME.txt", b"b")],
        ):
            with self.subTest(entries=entries):
                digest = self.write_zip(entries)
                with self.assertRaises(ValueError):
                    download.verify_and_extract(self.archive, self.output, digest)
                self.assertFalse(self.output.exists())

    def test_pinned_identity_rejects_different_run_source_or_digest(self):
        expected = dict(artifact_id=12, name="expected", run_id=34, source_sha="a" * 40, digest="b" * 64)
        metadata = dict(id=12, name="expected", expired=False, workflow_run=dict(id=34, head_sha="a" * 40), digest="sha256:" + "b" * 64)
        download.validate_metadata(metadata, **expected)
        for override in (dict(run_id=35), dict(source_sha="c" * 40), dict(digest="d" * 64)):
            with self.subTest(override=override), self.assertRaises(ValueError):
                download.validate_metadata(metadata, **(expected | override))

    def test_token_is_never_forwarded_to_signed_redirect(self):
        request = urllib.request.Request("https://api.github.com/example", headers={"Authorization": "Bearer secret", "Cookie": "sensitive", "Accept": "application/zip"})
        redirected = download.ReadOnlyHttpsRedirect().redirect_request(
            request, None, 302, "Found", {}, "https://storage.example.invalid/artifact?signature=private",
        )
        self.assertIsNone(redirected.get_header("Authorization"))
        self.assertIsNone(redirected.get_header("Cookie"))
        self.assertEqual(redirected.get_header("Accept"), "application/zip")
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            download.ReadOnlyHttpsRedirect().redirect_request(request, None, 302, "Found", {}, "http://storage.example.invalid/file")


if __name__ == "__main__":
    unittest.main()
