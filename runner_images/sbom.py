"""Derive the signable SPDX package inventory from a complete file-level SBOM."""

import hashlib
import json
from pathlib import Path

# GitHub's attestation service rejects predicates above 16 MiB.
ATTESTATION_LIMIT = 16 * 1024 * 1024


def package_sbom(full: Path) -> dict[str, object]:
    """Sign every package plus a checksum binding the complete file-level SBOM."""
    document = json.loads(full.read_text())
    source_namespace = document["documentNamespace"]
    removed = {
        item["SPDXID"]
        for kind in ("files", "snippets")
        for item in document.pop(kind, [])
    }
    for package in document["packages"]:
        package["filesAnalyzed"] = False
        package.pop("hasFiles", None)
        package.pop("licenseInfoFromFiles", None)
        package.pop("packageVerificationCode", None)
    document["relationships"] = [
        relationship
        for relationship in document.get("relationships", [])
        if relationship["spdxElementId"] not in removed
        and relationship["relatedSpdxElement"] not in removed
    ]
    document["documentNamespace"] = source_namespace + "/package-attestation"
    document.setdefault("externalDocumentRefs", []).append(
        {
            "externalDocumentId": "DocumentRef-Full-SBOM",
            "spdxDocument": source_namespace,
            "checksum": {
                "algorithm": "SHA256",
                "checksumValue": hashlib.sha256(full.read_bytes()).hexdigest(),
            },
        }
    )
    return document


def write_attestation_sbom(full: Path, target: Path) -> None:
    data = json.dumps(package_sbom(full), separators=(",", ":")) + "\n"
    if len(data.encode()) > ATTESTATION_LIMIT:
        raise ValueError("package SBOM exceeds the attestation service limit")
    target.write_text(data)
