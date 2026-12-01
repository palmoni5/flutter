"""Download a pinned Actions ZIP, enforcing its digest before extracting any file.

The token is sent only to the fixed GitHub API endpoint. Redirected downloads use
HTTPS without Authorization, including when GitHub returns a signed storage URL.
Neither credentials nor signed URLs are written to evidence or error messages.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile


REPOSITORY = "palmoni5/flutter"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts"


class ReadOnlyHttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or not target.hostname or target.username or target.password:
            raise ValueError("Artifact redirect must use HTTPS without URL credentials")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            # urllib otherwise copies request headers across hosts. Never forward
            # a GitHub token to the storage service, even on a same-host redirect.
            redirected.remove_header("Authorization")
            redirected.remove_header("Cookie")
        return redirected


def validate_metadata(metadata, *, artifact_id, name, run_id, source_sha, digest):
    if not re.fullmatch(r"[a-f0-9]{40}", source_sha):
        raise ValueError("A full lowercase original build SHA is required")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("A full lowercase artifact SHA256 is required")
    workflow = metadata.get("workflow_run") or {}
    if (
        metadata.get("id") != artifact_id
        or metadata.get("name") != name
        or metadata.get("expired") is not False
        or workflow.get("id") != run_id
        or workflow.get("head_sha") != source_sha
        or metadata.get("digest") != f"sha256:{digest}"
    ):
        raise ValueError("The artifact identity, original build run or pinned digest differs")


def archive_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_and_extract(archive, destination, expected_sha256):
    actual = archive_sha256(archive)
    if actual != expected_sha256:
        raise ValueError("Downloaded artifact ZIP bytes differ from the pinned SHA256")
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("Artifact extraction destination must be empty")
    with zipfile.ZipFile(archive) as zipped:
        seen = set()
        files = []
        for info in zipped.infolist():
            name = info.filename
            path = PurePosixPath(name)
            mode = info.external_attr >> 16
            if (
                not name
                or "\\" in name
                or ":" in name
                or path.is_absolute()
                or ".." in path.parts
                or stat.S_ISLNK(mode)
                or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
            ):
                raise ValueError("Artifact ZIP contains an unsafe or non-regular entry")
            key = str(path).casefold()
            if key in seen:
                raise ValueError("Artifact ZIP contains duplicate or case-colliding paths")
            seen.add(key)
            if not info.is_dir():
                files.append(info)
        if not files:
            raise ValueError("Artifact ZIP contains no files")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Stage every file only after checking the complete directory and digest.
        with tempfile.TemporaryDirectory(prefix="artifact-extract-", dir=destination.parent) as temp:
            stage = Path(temp) / "contents"
            stage.mkdir()
            for info in files:
                target = stage.joinpath(*PurePosixPath(info.filename).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zipped.open(info) as incoming, target.open("wb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            if destination.exists():
                destination.rmdir()
            stage.replace(destination)
    return {"sha256": actual, "bytes": archive.stat().st_size, "files": len(files)}


def download(*, artifact_id, name, run_id, source_sha, digest, destination, evidence):
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise ValueError("A read-only Actions token is required in GH_TOKEN")
    if artifact_id <= 0 or run_id <= 0:
        raise ValueError("A positive artifact and original run ID are required")
    opener = urllib.request.build_opener(ReadOnlyHttpsRedirect())
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Otzaria-pinned-artifact-diagnostics",
    }
    request = urllib.request.Request(f"{API_ROOT}/{artifact_id}", headers=headers)
    try:
        with opener.open(request, timeout=120) as response:
            metadata = json.load(response)
        validate_metadata(
            metadata, artifact_id=artifact_id, name=name, run_id=run_id,
            source_sha=source_sha, digest=digest,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="artifact-download-", dir=destination.parent) as temp:
            archive = Path(temp) / "artifact.zip"
            request = urllib.request.Request(f"{API_ROOT}/{artifact_id}/zip", headers=headers)
            with opener.open(request, timeout=120) as incoming, archive.open("wb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            verified = verify_and_extract(archive, destination, digest)
    except urllib.error.HTTPError as error:
        raise ValueError(f"Artifact request failed with HTTP {error.code}; URL and credentials omitted") from None
    except urllib.error.URLError:
        raise ValueError("Artifact HTTPS request failed; URL and credentials omitted") from None
    receipt = {
        "repository": REPOSITORY,
        "artifactId": artifact_id,
        "artifactName": name,
        "originalRunId": run_id,
        "sourceCommit": source_sha,
        "apiDigest": metadata["digest"],
        "downloadedZip": verified,
        "digestVerifiedBeforeExtraction": True,
        "authorizationForwardedToRedirect": False,
    }
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-id", required=True, type=int)
    parser.add_argument("--artifact-name", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = download(
            artifact_id=args.artifact_id, name=args.artifact_name,
            run_id=args.run_id, source_sha=args.source_sha, digest=args.sha256,
            destination=args.output, evidence=args.evidence,
        )
    except (ValueError, OSError, zipfile.BadZipFile) as error:
        parser.exit(1, f"Artifact verification failed: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
