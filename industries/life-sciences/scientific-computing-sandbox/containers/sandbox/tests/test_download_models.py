# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""download-models.py: the build-time download of pretrained weights into a Hugging Face Hub cache."""

import hashlib
import importlib.util
import io
import json
import stat
from pathlib import Path
from types import ModuleType

import pytest

SANDBOX_DIR = Path(__file__).parent.parent
REVISION = "0123456789abcdef0123456789abcdef01234567"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("download_models", SANDBOX_DIR / "download-models.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dl = _module()


def _lock(tmp_path: Path, contents: dict[str, bytes], **overrides) -> Path:
    entry = {
        "repo": "owner/model-1",
        "revision": REVISION,
        "license": "apache-2.0",
        "files": [{"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for p, b in contents.items()],
    }
    entry.update(overrides)
    lock = tmp_path / "models.lock"
    lock.write_text(json.dumps({"models": [entry]}))
    return lock


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """URL -> body for the fake Hub; records the URLs requested."""
    bodies: dict[str, bytes] = {}

    def fake_open(url: str, timeout: int):
        assert timeout == dl.TIMEOUT_S
        return io.BytesIO(bodies[url])

    monkeypatch.setattr(dl.OPENER, "open", fake_open)
    return bodies


def test_writes_the_hub_cache_layout(tmp_path: Path, served: dict[str, bytes]) -> None:
    files = {"config.json": b"{}", "sub/model.safetensors": b"weights"}
    for path, body in files.items():
        served[f"https://huggingface.co/owner/model-1/resolve/{REVISION}/{path}"] = body
    cache = tmp_path / "hub"
    dl.download(_lock(tmp_path, files), cache)

    repo = cache / "models--owner--model-1"
    assert (repo / "refs" / "main").read_text() == REVISION
    for path, body in files.items():
        written = repo / "snapshots" / REVISION / path
        assert written.read_bytes() == body
        assert stat.S_IMODE(written.stat().st_mode) == 0o644
    assert not list(cache.rglob("*.partial"))


def test_rejects_a_file_whose_hash_does_not_match(tmp_path: Path, served: dict[str, bytes]) -> None:
    lock = _lock(tmp_path, {"config.json": b"{}"})
    served[f"https://huggingface.co/owner/model-1/resolve/{REVISION}/config.json"] = b"[]"
    with pytest.raises(SystemExit, match="SHA-256"):
        dl.download(lock, tmp_path / "hub")
    assert not list((tmp_path / "hub").rglob("config.json*"))


def test_retries_a_truncated_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A body cut short raises http.client.IncompleteRead, which is not an OSError; it is retried like one."""
    body = b"weights"
    attempts: list[str] = []

    class Truncated(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            raise dl.http.client.IncompleteRead(b"we", len(body) - 2)

    def fake_open(url: str, timeout: int):
        attempts.append(url)
        return Truncated() if len(attempts) == 1 else io.BytesIO(body)

    monkeypatch.setattr(dl.OPENER, "open", fake_open)
    monkeypatch.setattr(dl.time, "sleep", lambda _: None)
    cache = tmp_path / "hub"
    dl.download(_lock(tmp_path, {"model.safetensors": body}), cache)

    assert len(attempts) == 2
    assert (cache / "models--owner--model-1" / "snapshots" / REVISION / "model.safetensors").read_bytes() == body
    assert not list(cache.rglob("*.partial"))


@pytest.mark.parametrize(
    "overrides",
    [
        {"repo": "../model"},
        {"revision": "main"},
        {"files": [{"path": "../escape", "size": 1, "sha256": "0" * 64}]},
        {"files": [{"path": "a", "size": 1, "sha256": "not-a-hash"}]},
    ],
)
def test_rejects_invalid_lock_entries(tmp_path: Path, served: dict[str, bytes], overrides: dict) -> None:
    with pytest.raises(SystemExit, match="models.lock"):
        dl.download(_lock(tmp_path, {"a": b"x"}, **overrides), tmp_path / "hub")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://example.com/", "ftp://example.com/", "data:,x"])
def test_opener_fetches_only_https(url: str) -> None:
    """No file, ftp, data or http handler: these fail before any request, and so do redirects to them."""
    with pytest.raises(dl.urllib.error.URLError, match="unknown url type"):
        dl.https_only_opener().open(url, timeout=1)
