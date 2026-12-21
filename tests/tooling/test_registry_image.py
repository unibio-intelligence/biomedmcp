"""Only the exact scanned platform may be published from the OCI layout."""

import importlib.util
import json
import tarfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/registry-image.py"
SPEC = importlib.util.spec_from_file_location("registry_image", SCRIPT)
registry_image = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(registry_image)
REVISION = "1" * 40
VERSION = "0.3.1"


def staged_image(tmp_path, *, extra_runtime=False, attestation_matches=True, version=VERSION):
    blobs = {}

    def blob(body):
        raw = json.dumps(body).encode()
        checksum = sha256(raw).hexdigest()
        blobs[f"blobs/sha256/{checksum}"] = raw
        return {"digest": f"sha256:{checksum}", "size": len(raw)}

    config = blob(
        {
            "config": {
                "Labels": {
                    "org.opencontainers.image.revision": REVISION,
                    "org.opencontainers.image.version": version,
                }
            }
        }
    )
    runtime = {**blob({"config": config}), "platform": {"os": "linux", "architecture": "amd64"}}
    provenance = {
        **blob({"layers": []}),
        "platform": {"os": "unknown", "architecture": "unknown"},
        "annotations": {
            "vnd.docker.reference.type": "attestation-manifest",
            "vnd.docker.reference.digest": runtime["digest"] if attestation_matches else "sha256:" + "a" * 64,
        },
    }
    children = [runtime, provenance]
    if extra_runtime:
        children.append({**runtime, "platform": {"os": "linux", "architecture": "arm64"}})
    index = {**blob({"manifests": children}), "mediaType": "application/vnd.oci.image.index.v1+json"}
    blobs["index.json"] = json.dumps({"manifests": [index]}).encode()
    path = tmp_path / "publish.tar"
    with tarfile.open(path, "w") as archive:
        for name, raw in blobs.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(raw)
            archive.addfile(entry, BytesIO(raw))
    receipt = {
        "result": "passed",
        "source_revision": REVISION,
        "archive_identity": {"image_config_digest": config["digest"], "os": "linux", "architecture": "amd64"},
        "scans": {"dependencies": {"result": "passed"}, "runtime": {"result": "passed"}},
    }
    return path, receipt, index, runtime, provenance


def test_qualified_index_returns_publication_descriptor(tmp_path):
    archive, receipt, index, runtime, provenance = staged_image(tmp_path)
    result = registry_image.checked_index(archive, receipt, revision=REVISION, version=VERSION)
    assert result["oci_index_digest"] == index["digest"]
    assert result["runtime_manifest_digest"] == runtime["digest"]
    assert result["provenance_manifest_digest"] == provenance["digest"]


def test_rebuilt_configuration_cannot_reuse_a_prior_scan(tmp_path):
    archive, receipt, *_ = staged_image(tmp_path)
    receipt["archive_identity"]["image_config_digest"] = "sha256:" + "f" * 64
    with pytest.raises(ValueError, match="differs from the scanned runtime"):
        registry_image.checked_index(archive, receipt, revision=REVISION, version=VERSION)


@pytest.mark.parametrize("scope", ["dependencies", "runtime"])
def test_failed_scan_cannot_qualify_an_image(tmp_path, scope):
    archive, receipt, *_ = staged_image(tmp_path)
    receipt["scans"][scope]["result"] = "failed"
    with pytest.raises(ValueError, match="scans must pass"):
        registry_image.checked_index(archive, receipt, revision=REVISION, version=VERSION)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"extra_runtime": True}, "one Linux AMD64 runtime"),
        ({"attestation_matches": False}, "Provenance must reference"),
        ({"version": "0.3.2"}, "Runtime version or source label"),
    ],
)
def test_registry_index_rejects_unqualified_subjects(tmp_path, options, message):
    archive, receipt, *_ = staged_image(tmp_path, **options)
    with pytest.raises(ValueError, match=message):
        registry_image.checked_index(archive, receipt, revision=REVISION, version=VERSION)


def test_registry_workflow_publishes_the_qualified_archive():
    workflow = yaml.safe_load((SCRIPT.parents[1] / ".github/workflows/registries.yml").read_text())
    steps = workflow["jobs"]["publish"]["steps"]
    prepare = next(step for step in steps if step.get("name") == "Build and scan the versioned OCI image")
    publish = next(step for step in steps if step.get("name") == "Publish the exact scanned OCI image")
    assert steps.index(prepare) < steps.index(publish)
    assert prepare["run"].index("docker load") < prepare["run"].index("scripts/scan-security.py")
    assert prepare["run"].index("scripts/scan-security.py") < prepare["run"].index(
        "scripts/registry-image.py"
    )
    assert "--push" not in prepare["run"] and "buildx build" not in publish["run"]
    assert "biomedmcp-oci.tar@$digest" in publish["run"]
    assert 'test "$published" = "$digest"' in publish["run"]
