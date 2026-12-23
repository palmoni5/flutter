import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

SOURCE = Path(__file__).resolve().parents[1] / "promotion.py"
spec = importlib.util.spec_from_file_location("promotion", SOURCE)
promotion = importlib.util.module_from_spec(spec)
spec.loader.exec_module(promotion)
LOCK = promotion.read_json(SOURCE.parent / "release-lock.json")
AUTHORIZATION = promotion.read_json(SOURCE.parent / "publication-authorization.json")


def original_metadata(source):
    run = {"id": source["runId"], "head_sha": source["headSha"], "head_branch": source["headBranch"],
           "path": source["workflowPath"], "run_attempt": source["runAttempt"], "status": "completed",
           "conclusion": source["runConclusion"], "repository": {"full_name": "palmoni5/flutter"}}
    job = {"id": source["jobId"], "run_id": source["runId"], "head_sha": source["headSha"],
           "run_attempt": source["runAttempt"], "name": source["jobName"], "status": "completed",
           "conclusion": source["jobConclusion"], "started_at": "2026-12-02T10:00:00Z",
           "completed_at": "2026-12-02T10:01:00Z"}
    artifact = {"id": source["artifactId"], "name": source["artifactName"], "expired": False,
                "size_in_bytes": source["artifactBytes"], "digest": "sha256:" + source["artifactSha256"],
                "created_at": "2026-12-02T10:00:30Z",
                "workflow_run": {"id": source["runId"], "head_sha": source["headSha"], "head_branch": source["headBranch"]}}
    return run, job, artifact


class PromotionGuards(unittest.TestCase):
    def test_reviewed_lock_and_separate_current_authorization(self):
        self.assertIs(promotion.check_lock(LOCK, AUTHORIZATION), LOCK)
        self.assertFalse(AUTHORIZATION["assetUploadDelegation"]["releaseCreateEditDeletePublishAllowed"])

    def test_wrong_release_identity_is_rejected(self):
        changed = copy.deepcopy(LOCK)
        changed["releases"]["sdk"]["id"] += 1
        with self.assertRaises(ValueError):
            promotion.check_lock(changed, AUTHORIZATION)

    def test_missing_current_authorization_is_rejected(self):
        changed = copy.deepcopy(AUTHORIZATION)
        changed["publicationAuthorized"] = False
        with self.assertRaises(ValueError):
            promotion.check_lock(LOCK, changed)

    def test_historical_native_failure_is_accepted_only_as_pinned(self):
        source = LOCK["sources"]["native-x64"]
        run, job, artifact = original_metadata(source)
        promotion.validate_source_metadata(source, run, job, artifact)
        self.assertEqual(job["conclusion"], "failure")
        job["conclusion"] = "success"
        with self.assertRaises(ValueError):
            promotion.validate_source_metadata(source, run, job, artifact)

    def test_source_head_job_attempt_and_artifact_mismatches_fail(self):
        source = LOCK["sources"]["sdk-x64"]
        for target, field, value in ((0, "head_sha", "0" * 40), (1, "id", 1),
                                     (1, "run_attempt", 9), (2, "size_in_bytes", 1),
                                     (2, "digest", "sha256:" + "0" * 64), (2, "expired", True)):
            with self.subTest(field=field, value=value):
                values = list(original_metadata(source))
                values[target][field] = value
                with self.assertRaises(ValueError):
                    promotion.validate_source_metadata(source, *values)

    def test_artifact_outside_exact_job_fails(self):
        source = LOCK["sources"]["control"]
        run, job, artifact = original_metadata(source)
        artifact["created_at"] = "2026-12-02T10:02:00Z"
        with self.assertRaises(ValueError):
            promotion.validate_source_metadata(source, run, job, artifact)

    def draft_api(self, *, key="sdk", branch=None, tag=None, author="palmoni5", draft=True, assets=None):
        record = LOCK["releases"][key]
        def get(path, **kwargs):
            if path == f"releases/{record['id']}":
                return {"id": record["id"], "tag_name": record["tagName"], "name": record["name"],
                        "author": {"login": author}, "draft": draft, "prerelease": False,
                        "target_commitish": record["targetBranch"], "body": "Human-authored release notes"}
            if path.startswith(f"releases/{record['id']}/assets?"):
                return assets or []
            if path == "git/ref/heads/" + record["targetBranch"]:
                return {"object": {"type": "commit", "sha": branch or record["targetCommit"]}}
            if path == "git/ref/tags/" + record["tagName"]:
                return None if tag is None else {"object": {"type": "commit", "sha": tag}}
            raise AssertionError(path)
        return get

    def test_exact_empty_human_draft_allows_missing_tag(self):
        with mock.patch.object(promotion, "api_get", side_effect=self.draft_api()):
            record, assets = promotion.check_draft(LOCK["releases"]["sdk"])
        self.assertFalse(record["tagExists"])
        self.assertEqual(assets, [])

    def test_moved_branch_wrong_tag_wrong_author_or_published_release_fails(self):
        for options in ({"key": "native", "branch": "0" * 40}, {"tag": "0" * 40}, {"author": "github-actions[bot]"}, {"draft": False}):
            with self.subTest(options=options), mock.patch.object(promotion, "api_get", side_effect=self.draft_api(**options)):
                with self.assertRaises(ValueError):
                    promotion.check_draft(LOCK["releases"][options.get("key", "sdk")])

    def test_any_existing_asset_collision_fails_without_mutation(self):
        with mock.patch.object(promotion, "api_get", side_effect=self.draft_api(assets=[{"name": "existing.zip"}])):
            with self.assertRaises(ValueError):
                promotion.check_draft(LOCK["releases"]["sdk"])

    def test_bad_download_digest_is_rejected_before_zip_access(self):
        data = b"not an archive"
        source = {"artifactId": 1, "artifactBytes": len(data), "artifactSha256": "0" * 64}
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            fake = mock.Mock()
            fake.open.return_value = io.BytesIO(data)
            with mock.patch.object(promotion, "opener", return_value=fake), mock.patch.object(promotion, "zip_directory") as inspect:
                with self.assertRaises(ValueError):
                    promotion.download_source(source, Path(temporary) / "input.zip")
                inspect.assert_not_called()

    def test_zip_traversal_and_case_collisions_fail(self):
        for names in (("../escape",), ("file.bin", "FILE.bin")):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "input.zip"
                with zipfile.ZipFile(path, "w") as zipped:
                    for name in names:
                        zipped.writestr(name, b"data")
                with self.assertRaises(ValueError):
                    promotion.zip_directory(path)

    def test_original_member_bytes_are_copied_without_repackaging(self):
        data = b"original archive bytes\r\n\x00"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "outer.zip"
            with zipfile.ZipFile(source, "w") as zipped:
                zipped.writestr("complete/original.zip", data)
            item = {"input": "native-x64", "member": "complete/original.zip", "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest()}
            promotion.copy_payload(item, {"native-x64": source}, root / "asset.zip")
            self.assertEqual((root / "asset.zip").read_bytes(), data)
            with self.assertRaises(ValueError):
                promotion.copy_payload(item, {"native-x64": source}, root / "asset.zip")

    def test_upload_is_only_fixed_asset_endpoint_and_checks_server_digest(self):
        expected = {"name": "example.zip", "bytes": 4, "sha256": "a" * 64}
        response = {"id": 5, "name": "example.zip", "size": 4, "digest": "sha256:" + "a" * 64,
                    "state": "uploaded", "uploader": {"login": "github-actions[bot]"}}
        completed = mock.Mock(returncode=0, stdout=json.dumps(response))
        with mock.patch.object(promotion.subprocess, "run", return_value=completed) as run:
            promotion.upload_asset(494700891, Path("example.zip"), expected)
            argv = run.call_args.args[0]
            self.assertEqual(argv[:4], ["gh", "api", "--method", "POST"])
            self.assertEqual(argv[4], "https://uploads.github.com/repos/palmoni5/flutter/releases/494700891/assets?name=example.zip")
            response["digest"] = "sha256:" + "b" * 64
            completed.stdout = json.dumps(response)
            with self.assertRaises(ValueError):
                promotion.upload_asset(494700891, Path("example.zip"), expected)

    def test_unknown_release_upload_is_refused_before_any_subprocess(self):
        with mock.patch.object(promotion.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                promotion.upload_asset(1, Path("example.zip"), {"name": "example.zip"})
            run.assert_not_called()

    def test_upload_requires_exact_actor_repository_and_branch(self):
        env = {"GITHUB_REPOSITORY": "palmoni5/flutter", "GITHUB_ACTOR": "somebody-else",
               "GITHUB_REF": "refs/heads/otzaria-release/windows-20261223", "GH_TOKEN": "test-only"}
        with mock.patch.dict(os.environ, env), mock.patch.object(promotion, "validate_local") as validate:
            with self.assertRaises(ValueError):
                promotion.publish_existing(LOCK, Path("unused"))
            validate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
