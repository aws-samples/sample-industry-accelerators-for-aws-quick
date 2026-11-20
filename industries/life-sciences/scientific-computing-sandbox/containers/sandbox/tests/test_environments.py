# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The environment layers: definitions, locks, the generated catalog, and the Dockerfile stages."""

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

import pytest

SANDBOX_DIR = Path(__file__).parent.parent


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "sandbox_environments", SANDBOX_DIR / "scripts" / "sandbox_environments.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


envs = _module()
LAYERS = envs.load_layers()
BY_ID = {layer.id: layer for layer in LAYERS}
DEPLOYED = [layer for layer in LAYERS if layer.deploy]


def test_layers_form_trees_rooted_at_general_and_agbase() -> None:
    assert LAYERS[0].id == "general" and LAYERS[0].parent is None
    assert [layer.id for layer in LAYERS if layer.parent is None] == ["general", "agbase"]
    assert {layer.id for layer in DEPLOYED} == {
        "general",
        "chem",
        "dicom",
        "vcf",
        "rnaseq",
        "multiomics",
        "sctraj",
        "autogluon",
    }
    assert not BY_ID["scbase"].deploy and not BY_ID["agbase"].deploy
    assert [item.id for item in envs.lineage(BY_ID["sctraj"], LAYERS)] == ["general", "scbase", "sctraj"]
    assert [item.id for item in envs.lineage(BY_ID["autogluon"], LAYERS)] == ["agbase", "autogluon"]


@pytest.mark.parametrize("layer", LAYERS, ids=lambda layer: layer.id)
def test_lock_pins_every_direct_dependency(layer) -> None:
    locked = envs.read_lock(layer.lock_file)
    for name, version in layer.pins.items():
        assert locked.get(name) == version, f"{layer.id}: {name}=={version} is not in its lock; run `make lock`"
    text = layer.lock_file.read_text()
    entries = re.findall(r"^[A-Za-z0-9][^\s]*==\S+ \\\n((?:\s+--hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)", text, re.M)
    assert len(entries) == len(locked), f"{layer.id}: every lock entry needs hashes"


@pytest.mark.parametrize("layer", [layer for layer in LAYERS if layer.parent], ids=lambda layer: layer.id)
def test_child_lock_keeps_every_parent_pin(layer) -> None:
    """A child stage installs on top of its parent's: a changed pin would duplicate or replace a parent package."""
    parent = envs.read_lock(BY_ID[layer.parent].lock_file)
    child = envs.read_lock(layer.lock_file)
    changed = {name: (version, child.get(name)) for name, version in parent.items() if child.get(name) != version}
    assert not changed, f"{layer.id} changes pins of {layer.parent}: {changed}; run `make lock`"


def test_no_gpu_builds_and_torch_only_as_the_cpu_build_under_agbase() -> None:
    for layer in LAYERS:
        locked = envs.read_lock(layer.lock_file)
        gpu = [name for name in locked if name.startswith(("nvidia-", "cuda-")) or name in ("triton", "jaxlib")]
        assert not gpu, f"{layer.id}: {gpu}"
        if "torch" in locked:
            chain = [item.id for item in envs.lineage(layer, LAYERS)]
            assert "agbase" in chain, f"{layer.id}: PyTorch belongs only to agbase and its descendants"
            assert locked["torch"].endswith("+cpu"), f"{layer.id}: torch {locked['torch']} is not the CPU-only build"
    # The CPU build comes from the PyTorch index, which serves only torch to this layer.
    assert "torch" in BY_ID["agbase"].pins
    assert BY_ID["agbase"].find_links == ["https://download.pytorch.org/whl/cpu/torch/"]


def test_other_indexes_serve_only_their_own_package() -> None:
    """A layer's explicit index supplies only the package that names it, and the lock tells the build where it is."""
    for layer in LAYERS:
        lines = [line for line in layer.lock_file.read_text().splitlines() if line.startswith("--")]
        assert lines == [f"--find-links {page}" for page in envs.lineage_find_links(layer, LAYERS)], layer.id


@pytest.mark.parametrize(
    "uv, message",
    [
        (
            {"index": [{"name": "x", "url": "https://example.test/simple"}], "sources": {"numpy": {"index": "x"}}},
            "explicit",
        ),
        ({"index": [{"name": "x", "url": "http://example.test", "explicit": True}]}, "https"),
        (
            {
                "index": [{"name": "x", "url": "https://example.test", "explicit": True}],
                "sources": {"numpy": {"index": "y"}},
            },
            "name one",
        ),
        (
            {
                "index": [{"name": "x", "url": "https://example.test", "explicit": True}],
                "sources": {"rich": {"index": "x"}},
            },
            "pinned",
        ),
        ({"sources": {"numpy": {"git": "https://example.test/numpy.git"}}}, "name one"),
    ],
)
def test_rejects_unsafe_index_sources(uv, message) -> None:
    with pytest.raises(ValueError, match=message):
        envs._find_links("demo", uv, {"numpy": "2.5.4"})


MODEL_LAYERS = [layer for layer in LAYERS if layer.models]


def test_models_are_baked_only_into_the_autogluon_environment() -> None:
    assert [layer.id for layer in MODEL_LAYERS] == ["autogluon"]
    repos = [m["repo"] for m in BY_ID["autogluon"].models]
    assert {"autogluon/chronos-2", "autogluon/chronos-2-small", "Datadog/Toto-2.0-22m", "jingang/TabICL"} <= set(repos)
    assert not any("mitra" in repo for repo in repos), "Mitra is too slow on CPU; see environments/autogluon"


@pytest.mark.parametrize("layer", MODEL_LAYERS, ids=lambda layer: layer.id)
def test_models_lock_pins_every_file_with_an_allowed_license(layer) -> None:
    locked = {entry["repo"]: entry for entry in envs.read_models_lock(layer.models_lock_file)}
    assert set(locked) == {m["repo"] for m in layer.models}, f"{layer.id}: run `make lock`"
    for model in layer.models:
        entry = locked[model["repo"]]
        assert envs.REVISION.match(entry["revision"]), model["repo"]
        assert entry["license"] in envs.ALLOWED_MODEL_LICENSES, (model["repo"], entry["license"])
        assert [f["path"] for f in entry["files"]] == model["files"], f"{layer.id}: run `make lock`"
        for item in entry["files"]:
            assert envs.SHA256.match(item["sha256"]) and item["size"] > 0, (model["repo"], item["path"])


def test_layers_without_models_have_no_models_lock() -> None:
    for layer in LAYERS:
        assert layer.models_lock_file.is_file() == bool(layer.models), layer.id


@pytest.mark.parametrize(
    "models, message",
    [
        ([{"repo": "not-a-repo", "files": ["a"], "summary": "x"}], "Hugging Face model ID"),
        ([{"repo": "o/n", "files": ["../a"], "summary": "x"}], "relative file paths"),
        ([{"repo": "o/n", "files": ["b", "a"], "summary": "x"}], "sorted"),
        ([{"repo": "o/n", "files": ["a"]}], "exactly a repo, files and a summary"),
        ([{"repo": "o/n", "files": ["a"], "summary": "x"}] * 2, "once"),
    ],
)
def test_rejects_invalid_model_definitions(tmp_path, monkeypatch, models, message) -> None:
    layer_dir = tmp_path / "demo"
    layer_dir.mkdir()
    entries = "".join(
        "[[tool.code-sandbox.models]]\n" + "".join(f"{key} = {value!r}\n" for key, value in model.items())
        for model in models
    ).replace("'", '"')
    (layer_dir / "pyproject.toml").write_text(
        '[project]\nname = "sandbox-env-demo"\ndescription = "d"\ndependencies = []\n'
        '[tool.code-sandbox]\ntitle = "t"\nuse-for = ["u"]\n' + entries
    )
    with pytest.raises(ValueError, match=message):
        envs._load(layer_dir)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://example.com/", "ftp://example.com/", "data:,x"])
def test_hub_opener_fetches_only_https(url) -> None:
    with pytest.raises(envs.urllib.error.URLError, match="unknown url type"):
        envs.HF_OPENER.open(url, timeout=1)


def test_model_lock_rejects_licenses_outside_the_allowlist(monkeypatch) -> None:
    info = {"sha": "a" * 40, "gated": False, "tags": ["license:cc-by-nc-4.0"], "siblings": []}
    monkeypatch.setattr(envs, "_hf_get", lambda path: json.dumps(info).encode())
    with pytest.raises(ValueError, match="cc-by-nc-4.0"):
        envs._lock_model("demo", {"repo": "o/n", "files": ["a"], "summary": "x"}, "main")
    info.update(tags=["license:apache-2.0"], gated="manual")
    with pytest.raises(ValueError, match="gated"):
        envs._lock_model("demo", {"repo": "o/n", "files": ["a"], "summary": "x"}, "main")


def test_catalog_is_current() -> None:
    assert envs.CATALOG_FILE.read_text() == envs.render_catalog(envs.catalog()), (
        "lib/sandbox/catalog.json is stale: run `npm run environments:catalog`"
    )


def test_readme_environment_table_is_current() -> None:
    readme = envs.README_FILE.read_text()
    assert envs.updated_readme(readme, envs.render_readme_table(envs.catalog())) == readme, (
        "the README environment table is stale: run `npm run environments:catalog`"
    )


def test_catalog_lists_versions_from_the_locks() -> None:
    catalog = envs.catalog()
    by_id = {env["id"]: env for env in catalog["environments"]}
    chem = by_id["chem"]
    assert [p["name"] for p in chem["packages"]] == ["numpy", "pandas", "scipy", "rdkit", "mmpdb"]
    assert {p["name"]: p.get("import") for p in chem["packages"]}["mmpdb"] == "mmpdblib"
    assert chem["installed"]["rdkit"] == BY_ID["chem"].pins["rdkit"]
    sctraj = by_id["sctraj"]
    assert {"scanpy", "scvelo", "cellrank", "squidpy"} <= {p["name"] for p in sctraj["packages"]}
    assert "matplotlib" in {p["name"] for p in sctraj["also_installed"]}
    assert [p["name"] for p in by_id["dicom"]["programs"]] == ["dcm2niix"]
    autogluon = by_id["autogluon"]
    packages = {p["name"] for p in autogluon["packages"]}
    assert {"torch", "autogluon-tabular", "autogluon-timeseries", "tabicl"} <= packages
    assert autogluon["models"][0]["repo"] == "autogluon/chronos-2" and autogluon["models"][0]["layer"] == "autogluon"
    licenses = {m["repo"]: m["license"] for m in autogluon["models"]}
    assert licenses.pop("jingang/TabICL") == "bsd-3-clause"
    assert set(licenses.values()) == {"apache-2.0"}
    assert not by_id["chem"]["models"]


def test_dockerfile_has_a_stage_per_layer_on_its_parent() -> None:
    dockerfile = (SANDBOX_DIR / "Dockerfile").read_text()
    stages = {child: parent for parent, child in re.findall(r"^FROM (\S+) AS env-(\w+)$", dockerfile, re.M)}
    assert set(stages) == set(BY_ID), "add a Dockerfile stage for each environment layer"
    for layer in LAYERS:
        assert stages[layer.id] == (f"env-{layer.parent}" if layer.parent else "base"), layer.id
        assert f"source=environments/{layer.id}/requirements.txt" in dockerfile, layer.id


def test_dockerfile_downloads_each_layers_models_in_its_own_stage() -> None:
    dockerfile = (SANDBOX_DIR / "Dockerfile").read_text()
    model_stages = re.findall(r"^FROM python-base AS models-(\w+)$", dockerfile, re.M)
    assert sorted(model_stages) == sorted(layer.id for layer in MODEL_LAYERS)
    for layer in MODEL_LAYERS:
        assert f"source=environments/{layer.id}/models.lock,target=/tmp/models.lock" in dockerfile, layer.id
        stage = dockerfile.split(f"AS env-{layer.id}\n", 1)[1].split("\nFROM ", 1)[0]
        assert f"COPY --from=models-{layer.id} /models /opt/models/hub" in stage, layer.id
    assert dockerfile.count("COPY --from=models-") == len(MODEL_LAYERS)


def test_build_requirements_are_hashed_and_pinned() -> None:
    locked = envs.read_lock(SANDBOX_DIR / "build-requirements.txt")
    assert {"uv", "setuptools"} <= set(locked)
    assert "--hash=sha256:" in (SANDBOX_DIR / "build-requirements.txt").read_text()


def test_dockerignore_admits_only_what_the_build_needs() -> None:
    ignore = (SANDBOX_DIR / ".dockerignore").read_text().split()
    assert ignore[0] == "**"
    assert "!environments/*/requirements.txt" in ignore and "!environments/*/pyproject.toml" in ignore
    assert "!environments/*/models.lock" in ignore and "!download-models.py" in ignore
