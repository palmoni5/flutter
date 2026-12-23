"""Promote pinned existing bytes into two human-created draft releases.

The sole remote mutation is POST /releases/{fixed_id}/assets on uploads.github.com.
This helper never creates, edits, deletes or publishes a release or Git ref.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
REPOSITORY = "palmoni5/flutter"
API = f"https://api.github.com/repos/{REPOSITORY}"
FIXED_RELEASES = {
    "sdk": (494700891, "otzaria-3.50.1-sdk.2", "2289e3eb80a5dfcbaa0ee47b55e5d7cb22053626"),
    "native": (494700904, "otzaria-3.50.1-native.2", "6d5933cd65030228e234b9cae389bf6c4eaf071e"),
}
ENGINE_FILES = ("flutter_windows.dll", "flutter_windows.dll.exp", "flutter_windows.dll.lib", "flutter_windows.dll.pdb")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def check_lock(lock, authorization):
    require(lock["schemaVersion"] == 1 and lock["repository"] == REPOSITORY, "Unexpected promotion repository/schema.")
    require(lock["workflowBranch"] == "otzaria-release/windows-20261223" and lock["requiredActor"] == "palmoni5",
            "Unexpected workflow branch or actor.")
    require(set(lock["releases"]) == set(FIXED_RELEASES), "The two exact draft releases are required.")
    for key, (identity, tag, target) in FIXED_RELEASES.items():
        record = lock["releases"][key]
        require((record["id"], record["tagName"], record["targetCommit"]) == (identity, tag, target)
                and record["author"] == "palmoni5" and record["draft"] is True and record["prerelease"] is False,
                "A release identity differs from the authorized draft.")
    require(authorization["publicationAuthorized"] is True
            and authorization["regularOtzariaBuildIntegrationAuthorized"] is True
            and authorization["historicalEvidenceUnmodified"] is True
            and authorization["historicalCandidateReleaseApprovalRemainsFalse"] is True
            and authorization["authorizationDate"] == "2026-12-23"
            and authorization["draftReleaseIds"] == {k: v[0] for k, v in FIXED_RELEASES.items()},
            "Explicit current publication authorization is missing or changed.")
    require(authorization["assetUploadDelegation"]["releaseCreateEditDeletePublishAllowed"] is False,
            "Automation must only upload to the existing drafts.")
    require(digest(ROOT / "publication-authorization.json") == lock["authorizationSha256"],
            "Authorization source bytes differ from the reviewed lock.")
    seen = set()
    for item in lock["payloads"]:
        require(item["release"] in FIXED_RELEASES and re.fullmatch(r"[A-Za-z0-9_.-]+", item["name"]),
                "Asset names must be fixed flat filenames.")
        key = (item["release"], item["name"].casefold())
        require(key not in seen, "Duplicate or case-colliding release asset.")
        seen.add(key)
        require(re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) and isinstance(item["bytes"], int)
                and item["bytes"] > 0, "Every payload requires its exact byte count and SHA256.")
        require(item["input"] == "authorization" or item["input"] in lock["sources"], "Unknown source artifact.")
    require(lock["sources"]["native-x64"]["jobConclusion"] == "failure"
            and lock["sources"]["control"]["jobConclusion"] == "success",
            "Do not rewrite the historical native failure or substitute the paired control.")
    return lock


class ReadOnlyHttpsRedirect(urllib.request.HTTPRedirectHandler):
    """Same credential boundary used by the previously verified artifact helper."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        require(target.scheme == "https" and target.hostname and not target.username and not target.password,
                "Artifact redirect must use HTTPS without URL credentials.")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Authorization")
            redirected.remove_header("Cookie")
        return redirected


def opener():
    return urllib.request.build_opener(ReadOnlyHttpsRedirect())


def request(url):
    token = os.environ.get("GH_TOKEN")
    require(token, "GH_TOKEN is required; credentials are never written to evidence.")
    return urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "Otzaria-pinned-release-promotion",
    })


def api_get(path, *, missing=False):
    require(not path.startswith("/") and ".." not in path and "://" not in path, "Invalid fixed API path.")
    try:
        with opener().open(request(f"{API}/{path}"), timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if missing and error.code == 404:
            return None
        raise ValueError(f"GitHub read failed with HTTP {error.code}; credentials and URL omitted.") from None
    except urllib.error.URLError:
        raise ValueError("GitHub HTTPS read failed; credentials and URL omitted.") from None


def resolve_ref(ref):
    obj = ref["object"]
    for _ in range(5):
        if obj["type"] == "commit":
            return obj["sha"]
        require(obj["type"] == "tag", "Ref does not point to a commit or annotated tag.")
        obj = api_get(f"git/tags/{obj['sha']}")["object"]
    raise ValueError("Annotated tag chain is unexpectedly deep.")


def release_assets(identity):
    result = []
    for page in range(1, 11):
        values = api_get(f"releases/{identity}/assets?per_page=100&page={page}")
        require(isinstance(values, list), "Release asset response is not a list.")
        result.extend(values)
        if len(values) < 100:
            return result
    raise ValueError("Unexpectedly many release assets.")


def check_draft(record, *, empty=True):
    release = api_get(f"releases/{record['id']}")
    require(release.get("id") == record["id"] and release.get("tag_name") == record["tagName"]
            and release.get("name") == record["name"] and release.get("author", {}).get("login") == "palmoni5"
            and release.get("draft") is True and release.get("prerelease") is False
            and release.get("target_commitish") == record["targetBranch"],
            "The exact palmoni5-authored draft release no longer matches.")
    # The SDK branch has moved on since its pinned commit, so that draft targets the commit itself.
    if record["targetBranch"] != record["targetCommit"]:
        branch = api_get("git/ref/heads/" + record["targetBranch"])
        require(resolve_ref(branch) == record["targetCommit"], "Draft target branch moved from its pinned commit.")
    tag = api_get("git/ref/tags/" + record["tagName"], missing=True)
    if tag is not None:
        require(resolve_ref(tag) == record["targetCommit"], "An existing release tag points to a different commit.")
    assets = release_assets(record["id"])
    if empty:
        require(not assets, "Existing draft release assets would collide; no overwrite or deletion is allowed.")
    return {
        "id": release["id"], "name": release["name"], "tagName": release["tag_name"],
        "author": release["author"]["login"], "draft": release["draft"], "prerelease": release["prerelease"],
        "targetBranch": record["targetBranch"], "resolvedTargetCommit": record["targetCommit"],
        "tagExists": tag is not None, "bodySha256": sha_bytes((release.get("body") or "").encode("utf-8")),
    }, assets


def validate_source_metadata(source, run, job, artifact):
    require(run.get("id") == source["runId"] and run.get("head_sha") == source["headSha"]
            and run.get("head_branch") == source["headBranch"] and run.get("path") == source["workflowPath"]
            and run.get("run_attempt") == source["runAttempt"] and run.get("status") == "completed"
            and run.get("conclusion") == source["runConclusion"]
            and run.get("repository", {}).get("full_name") == REPOSITORY, "Original workflow run identity differs.")
    require(job.get("id") == source["jobId"] and job.get("run_id") == source["runId"]
            and job.get("head_sha") == source["headSha"] and job.get("run_attempt") == source["runAttempt"]
            and job.get("name") == source["jobName"] and job.get("status") == "completed"
            and job.get("conclusion") == source["jobConclusion"], "Original producing job identity/status differs.")
    workflow = artifact.get("workflow_run") or {}
    require(artifact.get("id") == source["artifactId"] and artifact.get("name") == source["artifactName"]
            and artifact.get("expired") is False and artifact.get("size_in_bytes") == source["artifactBytes"]
            and artifact.get("digest") == "sha256:" + source["artifactSha256"]
            and workflow.get("id") == source["runId"] and workflow.get("head_sha") == source["headSha"]
            and workflow.get("head_branch") == source["headBranch"], "Original artifact identity/digest differs.")
    stamp = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp(job["started_at"]) <= stamp(artifact["created_at"]) <= stamp(job["completed_at"]),
            "Artifact was not created within its exact pinned producing job.")


def validate_remote(lock, *, include_drafts=True):
    # Draft visibility can require push access. The preliminary read-only job
    # checks sources; the upload job checks both drafts before downloading bytes.
    drafts = ({key: check_draft(record)[0] for key, record in lock["releases"].items()}
              if include_drafts else {})
    runs, jobs, receipts = {}, {}, {}
    for key, source in lock["sources"].items():
        run_id, job_id = source["runId"], source["jobId"]
        if run_id not in runs:
            runs[run_id] = api_get(f"actions/runs/{run_id}")
        if job_id not in jobs:
            jobs[job_id] = api_get(f"actions/jobs/{job_id}")
        artifact = api_get(f"actions/artifacts/{source['artifactId']}")
        validate_source_metadata(source, runs[run_id], jobs[job_id], artifact)
        receipts[key] = {**source, "apiMetadataVerified": True, "artifactCreatedAt": artifact["created_at"],
                         "jobStartedAt": jobs[job_id]["started_at"], "jobCompletedAt": jobs[job_id]["completed_at"]}
    return {"drafts": drafts, "sourceArtifacts": receipts}


def zip_directory(archive):
    result = {}
    with zipfile.ZipFile(archive) as zipped:
        for info in zipped.infolist():
            name, path, mode = info.filename, PurePosixPath(info.filename), info.external_attr >> 16
            require(name and "\\" not in name and ":" not in name and not path.is_absolute()
                    and ".." not in path.parts and not stat.S_ISLNK(mode)
                    and stat.S_IFMT(mode) in (0, stat.S_IFREG, stat.S_IFDIR), "Unsafe ZIP entry.")
            key = str(path).casefold()
            require(key not in result, "Duplicate or case-colliding ZIP entries.")
            result[key] = info
    require(result, "Empty ZIP.")
    return result


def download_source(source, destination):
    require(not destination.exists(), "Artifact download destination already exists.")
    expected = source["artifactBytes"]
    try:
        with opener().open(request(f"{API}/actions/artifacts/{source['artifactId']}/zip"), timeout=120) as response:
            with destination.open("xb") as output:
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    require(total <= expected, "Artifact download exceeds its pinned size.")
                    output.write(chunk)
    except (urllib.error.HTTPError, urllib.error.URLError):
        raise ValueError("Artifact download failed; URL and credentials omitted.") from None
    require(destination.stat().st_size == expected and digest(destination) == source["artifactSha256"],
            "Downloaded artifact bytes differ; no ZIP member has been extracted.")
    zip_directory(destination)


def copy_payload(item, inputs, destination):
    require(not destination.exists(), "Asset collision in local staging.")
    if item["input"] == "authorization":
        incoming = (ROOT / "publication-authorization.json").open("rb")
        archive = None
    elif item["member"] is None:
        incoming = inputs[item["input"]].open("rb")
        archive = None
    else:
        archive = zipfile.ZipFile(inputs[item["input"]])
        info = archive.getinfo(item["member"])
        require(not info.is_dir() and info.file_size == item["bytes"], "Pinned ZIP member size differs.")
        incoming = archive.open(info)
    try:
        with incoming, destination.open("xb") as output:
            shutil.copyfileobj(incoming, output, length=1024 * 1024)
    finally:
        if archive is not None:
            archive.close()
    require(destination.stat().st_size == item["bytes"] and digest(destination) == item["sha256"],
            "Staged asset differs from its exact pinned bytes.")


def member_bytes(archive, name):
    with zipfile.ZipFile(archive) as zipped:
        info = zipped.getinfo(name)
        require(not info.is_dir() and info.file_size <= 32 * 1024 * 1024, "Unexpected evidence member size.")
        return zipped.read(info)


def member_digest(archive, name):
    with zipfile.ZipFile(archive) as zipped, zipped.open(name) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def payload_path(work, item):
    return work / "assets" / item["release"] / item["name"]


def check_historical_gate(lock, gate, arch):
    expected = {"schemaVersion": 1, "purpose": "combined-sdk-test-candidate", "architecture": arch,
                "frameworkRevision": lock["frameworkRevision"], "compatibilityEngineVersion": lock["compatibilityEngineVersion"],
                "customEngineSourceCommit": lock["customEngineSourceCommit"],
                "customCompiledEngineContentHash": lock["customCompiledEngineContentHash"]}
    require(all(gate.get(key) == value for key, value in expected.items())
            and gate.get("candidateTestGatePassed") is True and gate.get("releaseApproval") is False,
            "Historical candidate gate identity/status changed.")
    status, shared = gate["nativeTestStatus"], lock["sharedBaselineFailure"]
    require(status["measurementComplete"] is True and status["requiredCustomTestsPassed"] is True
            and status["allNativeTestsPassed"] is False and status["architecture"] == "x64"
            and status["releaseApproval"] is False
            and status["baselineFailureNames"] == status["customFailureNames"] == [shared["test"]]
            and status["baselineFailureSignatures"] == {shared["test"]: shared["baselineSignature"]}
            and status["customFailureSignatures"] == {shared["test"]: shared["customSignature"]},
            "Paired-control proof or preserved AX baseline failure changed.")
    for kind, source_key in (("engine", "native-" + arch), ("runtime", "runtime-" + arch), ("control", "control")):
        receipt, source = gate["inputArtifacts"][kind], lock["sources"][source_key]
        require(receipt["artifactId"] == source["artifactId"] and receipt["artifactName"] == source["artifactName"]
                and receipt["originalRunId"] == source["runId"] and receipt["sourceCommit"] == source["headSha"]
                and receipt["downloadedZip"]["sha256"] == source["artifactSha256"]
                and receipt["downloadedZip"]["bytes"] == source["artifactBytes"]
                and receipt["digestVerifiedBeforeExtraction"] is True, "Candidate gate names different measured inputs.")


def validate_semantics(lock, work):
    sdk, native = work / "assets/sdk", work / "assets/native"
    for arch in ("x64", "arm64"):
        gate_path = sdk / f"candidate-gate-windows-{arch}.json"
        gate = read_json(gate_path)
        check_historical_gate(lock, gate, arch)
        combined = read_json(sdk / f"combined-candidate-evidence-windows-{arch}.json")
        archive = sdk / f"flutter-otzaria-3.50.1-windows-{arch}-native-test-candidate.zip"
        require(combined["assemblyWorkflowCommit"] == lock["sources"]["sdk-" + arch]["headSha"]
                and combined["releaseApproval"] is False and combined["baselineRestoreExercised"] is True
                and combined["archive"] == {"file": archive.name, "sha256": digest(archive), "bytes": archive.stat().st_size}
                and combined["candidateGateSha256"] == digest(gate_path), "Combined SDK archive/proof differs.")
        zip_directory(archive)
        embedded = "flutter/bin/cache/otzaria-native-candidate/"
        manifest = json.loads(member_bytes(archive, embedded + arch + "/manifest.json"))
        require(manifest == combined["overlay"] and combined["restoreResult"] == {**manifest, "state": "restored"},
                "Active SDK manifest or baseline restore evidence changed.")
        require(member_bytes(archive, embedded + "candidate-gate.json") == gate_path.read_bytes()
                and json.loads(member_bytes(archive, embedded + "combined-smoke.json")) == combined["smoke"],
                "Embedded SDK evidence differs from its reviewed original.")
        smoke = combined["smoke"]
        require(smoke["runtime"] == {"firstFrameworkFrameCompleted": True, "purpose": "combined-sdk-test-candidate-smoke"}
                and smoke["emittedDllSha256"] == smoke["ephemeralDllSha256"] == lock["engineDllSha256"][arch]
                and smoke["releaseApproval"] is False, "Completed SDK smoke proof differs.")
        provenance = manifest["provenance"]
        engine_zip = native / f"flutter_windows-windows-{arch}-release.zip"
        require(provenance["engineArchiveSha256"] == digest(engine_zip)
                and provenance["candidateGateSha256"] == digest(gate_path)
                and provenance["nativeTestStatus"] == gate["nativeTestStatus"]
                and provenance["releaseApproval"] is False, "SDK and original engine provenance are inconsistent.")
        entries = zip_directory(engine_zip)
        require(set(entries) == set(ENGINE_FILES), "Native archive must contain exactly the four original engine files.")
        for name in ENGINE_FILES:
            measured = member_digest(engine_zip, name)
            require(measured == provenance["engineBinarySha256"][name]
                    == member_digest(archive, f"flutter/bin/cache/artifacts/engine/windows-{arch}-release/{name}"),
                    "Original native and embedded SDK engine bytes differ.")
        dll = member_bytes(engine_zip, "flutter_windows.dll")
        offset = struct.unpack_from("<I", dll, 60)[0]
        require(dll[:2] == b"MZ" and dll[offset:offset + 4] == b"PE\0\0"
                and struct.unpack_from("<H", dll, offset + 4)[0] == {"x64": 0x8664, "arm64": 0xAA64}[arch]
                and sha_bytes(dll) == lock["engineDllSha256"][arch], "Native DLL architecture/hash differs.")
        original = read_json(native / f"engine-provenance-windows-{arch}.json")
        require(original["sourceCommit"] == original["workflowCommit"] == lock["customEngineSourceCommit"]
                and original["architecture"] == arch and original["releaseIntent"] == "test-only"
                and original["compatibilityEngineVersion"] == lock["compatibilityEngineVersion"],
                "Original native provenance was changed.")
        fixture = "flutter/engine/src/flutter/flutter_frontend_server/test/fixtures/.dart_tool/package_config.json"
        require(sha_bytes(member_bytes(archive, fixture)) == lock["fixtureSha256"], "Tracked SDK fixture is missing/changed.")
        require(member_bytes(archive, "flutter/bin/internal/engine.version").decode().strip()
                == lock["compatibilityEngineVersion"], "SDK compatibility engine identity changed.")


def promotion_context():
    return {key: os.environ.get(name) for key, name in {
        "workflowCommit": "GITHUB_SHA", "workflowRunId": "GITHUB_RUN_ID", "workflowRunAttempt": "GITHUB_RUN_ATTEMPT",
        "actor": "GITHUB_ACTOR", "repository": "GITHUB_REPOSITORY",
    }.items()}


def make_manifest(lock, key, context):
    release = lock["releases"][key]
    return {
        "schemaVersion": 1, "purpose": "otzaria-permanent-binary-promotion", "repository": REPOSITORY,
        "release": {"id": release["id"], "tagName": release["tagName"], "targetCommit": release["targetCommit"],
                    "author": "palmoni5"}, "noRebuild": True, "historicalEvidenceUnmodified": True,
        "frameworkRevision": lock["frameworkRevision"], "compatibilityEngineVersion": lock["compatibilityEngineVersion"],
        "customEngineSourceCommit": lock["customEngineSourceCommit"],
        "publicationAuthorization": {"asset": "publication-authorization.json", "sha256": lock["authorizationSha256"]},
        "sourceArtifacts": lock["sources"], "promotionWorkflow": context,
        "assets": [{"name": item["name"], "bytes": item["bytes"], "sha256": item["sha256"],
                    "source": {"artifactKey": item["input"], "member": item["member"]}}
                   for item in lock["payloads"] if item["release"] == key],
        "historicalCandidateReleaseApproval": False,
        "knownSharedBaselineFailure": lock["sharedBaselineFailure"],
    }


def stage(lock, work):
    require(not work.exists(), "Use a fresh staging directory; existing data is never overwritten.")
    work.mkdir(parents=True)
    remote = validate_remote(lock)
    write_json(work / "evidence/source-validation.json", remote)
    inputs = {}
    (work / "inputs").mkdir()
    for key, source in lock["sources"].items():
        inputs[key] = work / "inputs" / (key + ".zip")
        print(f"Downloading pinned source {key} ({source['artifactBytes']} bytes)", flush=True)
        download_source(source, inputs[key])
    for key in lock["releases"]:
        (work / "assets" / key).mkdir(parents=True)
    for item in lock["payloads"]:
        copy_payload(item, inputs, payload_path(work, item))
    validate_semantics(lock, work)
    context = promotion_context()
    for key in lock["releases"]:
        directory = work / "assets" / key
        write_json(directory / "promotion-manifest.json", make_manifest(lock, key, context))
        sums = "".join(f"{digest(path)}  {path.name}\n" for path in sorted(directory.iterdir()))
        (directory / "SHA256SUMS.txt").write_text(sums, encoding="utf-8")
    write_json(work / "evidence/staging-complete.json", {
        "sourceValidationPassed": True, "noRebuild": True, "historicalEvidenceUnmodified": True,
        "context": context, "lockSha256": digest(ROOT / "release-lock.json"),
        "assetCounts": {key: len(list((work / "assets" / key).iterdir())) for key in lock["releases"]},
    })
    return validate_local(lock, work)


def validate_local(lock, work):
    complete = read_json(work / "evidence/staging-complete.json")
    require(complete["sourceValidationPassed"] is True and complete["noRebuild"] is True
            and complete["lockSha256"] == digest(ROOT / "release-lock.json"), "Incomplete or mismatched staging.")
    result = {}
    for key in lock["releases"]:
        directory = work / "assets" / key
        planned = [item for item in lock["payloads"] if item["release"] == key]
        expected = {item["name"] for item in planned} | {"promotion-manifest.json", "SHA256SUMS.txt"}
        require({path.name for path in directory.iterdir()} == expected, "Missing or unexpected staged assets.")
        for item in planned:
            path = directory / item["name"]
            require(path.is_file() and not path.is_symlink() and path.stat().st_size == item["bytes"]
                    and digest(path) == item["sha256"], "A prepared payload changed.")
        require(read_json(directory / "promotion-manifest.json") == make_manifest(lock, key, complete["context"]),
                "Promotion manifest differs from the locked payload inventory.")
        sums = "".join(f"{digest(path)}  {path.name}\n" for path in sorted(directory.iterdir())
                       if path.name != "SHA256SUMS.txt")
        require((directory / "SHA256SUMS.txt").read_text(encoding="utf-8") == sums, "SHA256SUMS differs.")
        result[key] = [{"name": path.name, "bytes": path.stat().st_size, "sha256": digest(path)}
                       for path in sorted(directory.iterdir())]
    return result


def upload_asset(identity, path, expected):
    require(identity in {value[0] for value in FIXED_RELEASES.values()}, "Unexpected upload release ID.")
    url = f"https://uploads.github.com/repos/{REPOSITORY}/releases/{identity}/assets?name={urllib.parse.quote(path.name, safe='')}"
    process = subprocess.run(["gh", "api", "--method", "POST", url, "--input", str(path),
                              "-H", "Content-Type: application/octet-stream",
                              "-H", "Accept: application/vnd.github+json"],
                             capture_output=True, text=True, encoding="utf-8", timeout=1800)
    require(process.returncode == 0, f"Asset upload failed for {path.name}; no overwrite, rollback or release edit was attempted.")
    value = json.loads(process.stdout)
    require(value.get("name") == expected["name"] and value.get("size") == expected["bytes"]
            and value.get("digest") == "sha256:" + expected["sha256"] and value.get("state") == "uploaded",
            "Uploaded asset server digest/size differs.")
    return {key: value.get(key) for key in ("id", "name", "size", "digest", "state", "browser_download_url")} | {
        "uploader": value.get("uploader", {}).get("login"),
    }


def publish_existing(lock, work):
    require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
            and os.environ.get("GITHUB_ACTOR") == "palmoni5"
            and os.environ.get("GITHUB_REF") == "refs/heads/" + lock["workflowBranch"],
            "Asset upload requires the exact palmoni5-triggered repository/branch workflow.")
    require(os.environ.get("GH_TOKEN"), "The bounded upload job requires its GitHub token.")
    inventory = validate_local(lock, work)
    complete = read_json(work / "evidence/staging-complete.json")
    require(complete["context"] == promotion_context(), "Upload must use the staging from this exact workflow attempt.")
    for record in lock["releases"].values():
        check_draft(record, empty=True)
    receipt = {"schemaVersion": 1, "action": "upload-assets-to-existing-drafts-only", "complete": False,
               "releaseCreatedEditedDeletedOrPublished": False, "context": promotion_context(), "releases": {}}
    path = work / "evidence/asset-upload-receipt.json"
    try:
        for key, record in lock["releases"].items():
            check_draft(record, empty=True)
            entry = {"id": record["id"], "tagName": record["tagName"], "uploadedAssets": []}
            receipt["releases"][key] = entry
            write_json(path, receipt)
            for asset in inventory[key]:
                uploaded = upload_asset(record["id"], work / "assets" / key / asset["name"], asset)
                entry["uploadedAssets"].append(uploaded)
                write_json(path, receipt)
            after, actual = check_draft(record, empty=False)
            require(len(actual) == len(inventory[key]) and len({item["name"] for item in actual}) == len(actual),
                    "Unexpected release assets appeared during upload.")
            by_name = {item["name"]: item for item in actual}
            require(set(by_name) == {item["name"] for item in inventory[key]}, "Uploaded inventory differs.")
            for expected in inventory[key]:
                current = by_name[expected["name"]]
                require(current["size"] == expected["bytes"] and current.get("digest") == "sha256:" + expected["sha256"]
                        and current.get("state") == "uploaded", "Final server asset verification failed.")
            entry["verifiedDraft"] = after
            entry["allServerDigestsVerified"] = True
        receipt["complete"] = True
    except Exception as error:
        receipt["error"] = str(error)
        raise
    finally:
        write_json(path, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "stage", "publish-existing"))
    parser.add_argument("--work", type=Path)
    args = parser.parse_args()
    work = args.work.resolve() if args.work else None
    try:
        lock = check_lock(read_json(ROOT / "release-lock.json"), read_json(ROOT / "publication-authorization.json"))
        if args.mode == "validate":
            result = validate_local(lock, work) if work else validate_remote(lock, include_drafts=False)
        else:
            require(work is not None, "A fresh work path is required.")
            result = stage(lock, work) if args.mode == "stage" else publish_existing(lock, work)
        if work:
            write_json(work / "evidence" / (args.mode + "-result.json"), result)
        print(json.dumps({"mode": args.mode, "verified": True, "releaseCreatedEditedDeletedOrPublished": False}))
        return 0
    except Exception as error:
        if work and work.exists():
            write_json(work / "evidence/promotion-failure.json", {"mode": args.mode, "error": str(error),
                                                                "releaseCreatedEditedDeletedOrPublished": False})
        print(f"Promotion refused: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
