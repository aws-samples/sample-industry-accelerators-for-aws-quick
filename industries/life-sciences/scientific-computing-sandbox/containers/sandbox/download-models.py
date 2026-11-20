#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Downloads the pretrained weights of one environment layer into a Hugging Face Hub cache during the image build.

    python download-models.py <models.lock> <cache-dir>

models.lock (written by `make lock`) pins each Hugging Face repository to a commit and every file to its size and
SHA-256. Each file is fetched from that commit and checked before it is kept; any mismatch fails the build. The result
is the Hub's cache layout, so sandboxed code finds the files by repository ID with HF_HUB_OFFLINE=1:

    <cache-dir>/models--<owner>--<name>/refs/main               (the commit)
    <cache-dir>/models--<owner>--<name>/snapshots/<commit>/<path>

The Dockerfile runs this in a separate stage and copies only the cache into the image. Standard library only.
"""

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HF_ENDPOINT = "https://huggingface.co"
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
REVISION = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
CHUNK_BYTES = 1 << 20
ATTEMPTS = 3
TIMEOUT_S = 120


class HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """The Hub redirects large files to its CDN; follow redirects only to https URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.HTTPError(newurl, code, "refusing a redirect to a non-https URL", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(HttpsOnlyRedirects)


def validate(models: list[dict[str, Any]]) -> None:
    for model in models:
        if not (REPO.match(model["repo"]) and REVISION.match(model["revision"])):
            raise SystemExit(f"models.lock: invalid repository or revision for {model['repo']!r}")
        for item in model["files"]:
            path = item["path"]
            if not (FILE.match(path) and ".." not in path.split("/") and SHA256.match(item["sha256"])):
                raise SystemExit(f"models.lock: invalid file entry {path!r} in {model['repo']}")
            if not (isinstance(item["size"], int) and item["size"] >= 0):
                raise SystemExit(f"models.lock: invalid size for {path!r} in {model['repo']}")


def repo_dir(cache: Path, repo: str) -> Path:
    return cache / ("models--" + repo.replace("/", "--"))


def file_url(repo: str, revision: str, path: str) -> str:
    return f"{HF_ENDPOINT}/{repo}/resolve/{revision}/{urllib.parse.quote(path)}"


def fetch(url: str, dest: Path, size: int, sha256: str) -> None:
    """Downloads `url` to `dest`, keeping it only if its size and SHA-256 match. Retries network errors only."""
    partial = dest.with_name(dest.name + ".partial")
    for attempt in range(1, ATTEMPTS + 1):
        digest, received = hashlib.sha256(), 0
        try:
            # The URL starts with the fixed https HF_ENDPOINT; redirects stay on https.
            with OPENER.open(url, timeout=TIMEOUT_S) as response, open(partial, "wb") as out:  # nosec B310
                while chunk := response.read(CHUNK_BYTES):
                    digest.update(chunk)
                    received += len(chunk)
                    out.write(chunk)
        except OSError as err:
            partial.unlink(missing_ok=True)
            if attempt == ATTEMPTS:
                raise SystemExit(f"{url}: download failed: {err}") from err
            time.sleep(5 * attempt)
            continue
        if received != size or digest.hexdigest() != sha256:
            partial.unlink(missing_ok=True)
            raise SystemExit(f"{url}: expected {size} bytes with SHA-256 {sha256}, got {received} bytes")
        os.chmod(partial, 0o644)
        os.replace(partial, dest)
        return


def download(lock_file: Path, cache: Path) -> None:
    models = json.loads(lock_file.read_text())["models"]
    validate(models)
    for model in models:
        repo, revision = model["repo"], model["revision"]
        snapshot = repo_dir(cache, repo) / "snapshots" / revision
        for item in model["files"]:
            dest = snapshot / item["path"]
            dest.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            print(f"{repo}@{revision[:12]}: {item['path']} ({item['size'] / 1e6:.0f} MB)", file=sys.stderr)
            fetch(file_url(repo, revision, item["path"]), dest, item["size"], item["sha256"])
        refs = repo_dir(cache, repo) / "refs"
        refs.mkdir(mode=0o755, parents=True, exist_ok=True)
        (refs / "main").write_text(revision)
        os.chmod(refs / "main", 0o644)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    download(Path(sys.argv[1]), Path(sys.argv[2]))
