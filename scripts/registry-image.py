#!/usr/bin/env python3
"""Bind the public container security receipt to the OCI index being published."""

import argparse
import json
import re
import tarfile
from hashlib import sha256
from pathlib import Path


def checked_index(archive_path, receipt, *, revision, version):
    if (
        receipt.get("result") != "passed"
        or receipt.get("source_revision") != revision
        or any(
            receipt.get("scans", {}).get(scope, {}).get("result") != "passed"
            for scope in ("dependencies", "runtime")
        )
    ):
        raise ValueError("The dependency and runtime security scans must pass for this source revision")

    with tarfile.open(archive_path) as archive:
        names = archive.getnames()
        if len(names) != len(set(names)):
            raise ValueError("Ambiguous OCI archive members")

        def document(name, expected=None):
            entry = archive.getmember(name)
            if not entry.isfile() or entry.size > 1024 * 1024:
                raise ValueError("Invalid OCI identity member")
            raw = archive.extractfile(entry).read()
            if expected is not None and "sha256:" + sha256(raw).hexdigest() != expected:
                raise ValueError("OCI descriptor digest differs from its blob")
            return json.loads(raw)

        def descriptor(value):
            digest = value["digest"]
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise ValueError("Invalid OCI descriptor digest")
            return document("blobs/sha256/" + digest[7:], digest)

        roots = document("index.json")["manifests"]
        if len(roots) != 1 or roots[0]["mediaType"] != "application/vnd.oci.image.index.v1+json":
            raise ValueError("Expected one attested OCI index")
        index_root = roots[0]
        children = descriptor(index_root)["manifests"]
        runtimes = [
            item for item in children if item.get("platform") == {"os": "linux", "architecture": "amd64"}
        ]
        if len(children) != 2 or len(runtimes) != 1:
            raise ValueError("Expected one Linux AMD64 runtime and one provenance manifest")
        runtime = runtimes[0]
        attestations = [
            item
            for item in children
            if item.get("annotations", {}).get("vnd.docker.reference.digest") == runtime["digest"]
            and item["annotations"].get("vnd.docker.reference.type") == "attestation-manifest"
            and item.get("platform") == {"os": "unknown", "architecture": "unknown"}
        ]
        if len(attestations) != 1:
            raise ValueError("Provenance must reference the selected runtime")
        descriptor(attestations[0])
        config = descriptor(runtime)["config"]
        runtime_config = descriptor(config)

    expected_identity = {"image_config_digest": config["digest"], "architecture": "amd64", "os": "linux"}
    if receipt.get("archive_identity") != expected_identity:
        raise ValueError("The published runtime configuration differs from the scanned runtime")
    labels = runtime_config["config"]["Labels"]
    if (
        labels.get("org.opencontainers.image.revision") != revision
        or labels.get("org.opencontainers.image.version") != version
    ):
        raise ValueError("Runtime version or source label differs from the approved release")
    return {
        "oci_index_digest": index_root["digest"],
        "runtime_manifest_digest": runtime["digest"],
        "runtime_config_digest": config["digest"],
        "provenance_manifest_digest": attestations[0]["digest"],
        "source_revision": revision,
        "version": version,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        result = checked_index(
            args.archive, json.loads(args.receipt.read_bytes()), revision=args.revision, version=args.version
        )
    except (KeyError, OSError, TypeError, ValueError, tarfile.TarError) as exc:
        parser.exit(1, f"Registry image qualification failed: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
