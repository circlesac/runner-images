"""Validate local-build evidence, publish one CalVer release, retain its receipt."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import cast

from runner_images.qualification import digest, read_object, record
from runner_images.rebuild import gh
from runner_images.registry import record_publication
from runner_images.sbom import package_sbom, write_attestation_sbom


def oneup_command(profile: str, target: Path) -> list[str]:
    """Next CalVer from this profile's existing release tags."""
    return [
        "npx",
        "--yes",
        "@circlesac/oneup@^26.10.0",
        "version",
        "--source",
        "git",
        "--tag-prefix",
        f"tart-{profile}@",
        "--target",
        str(target),
    ]


def release_tag(profile: str, oneup_output: str) -> str:
    lines = oneup_output.strip().splitlines()
    version = lines[-1] if lines else ""
    if not re.fullmatch(r"[0-9]{2}\.[0-9]{1,2}\.[0-9]+", version):
        raise ValueError("oneup returned an invalid CalVer")
    return f"tart-{profile}@{version}"


def qualification_path(root: Path, key: str) -> Path:
    if not re.fullmatch(r"qualifications/tart/(xcode|xcode-android)/[a-f0-9]{64}", key):
        raise ValueError("invalid qualification path")
    path = root / key
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("qualification path must not contain symlinks")
    if digest(path / "qualification.json") != path.name:
        raise ValueError("qualification path does not match its content")
    return path


def prepare(root: Path, key: str, tag: str) -> dict[str, str]:
    original = qualification_path(root, key)
    receipt = read_object(original / "qualification.json")
    build = cast(dict[str, str], receipt["build"])
    if build.get("run_url") != "" or original.parent.name != build.get("profile"):
        raise ValueError("release requires matching local-build evidence")
    source = build["source_commit"]
    if not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError("invalid source commit")
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", source, "origin/main"],
        cwd=root,
        check=True,
    )
    # The local builder creates the tag: GITHUB_TOKEN cannot create a ref at a
    # commit whose workflow files differ from main's.
    if not re.fullmatch(
        rf"tart-{re.escape(build['profile'])}@[0-9]{{2}}\.[0-9]{{1,2}}\.[0-9]+", tag
    ):
        raise ValueError("invalid release tag")
    tagged = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if tagged != source:
        raise ValueError("release tag points to a different source")
    workspace = root / "artifacts/release"
    workspace.mkdir(parents=True, exist_ok=True)
    trusted = workspace / "source"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(trusted), source],
        cwd=root,
        check=True,
    )
    bundle = workspace / "bundle"
    shutil.copytree(original, bundle)
    for origin, name in (
        (trusted / "snapshots/github-hosted/macos-26.json", "reference.json"),
        (
            trusted / f"macos/accepted-missing/{build['profile']}.txt",
            "accepted-missing.txt",
        ),
    ):
        shutil.copyfile(origin, bundle / name)
    if (
        receipt.get("sbom_sha256") != digest(bundle / "sbom.spdx.json")
        or read_object(bundle / "sbom.spdx.json").get("spdxVersion") != "SPDX-2.3"
    ):
        raise ValueError("release requires a qualification-bound guest SBOM")
    # The complete file-level SBOM exceeds the attestation size limit; sign the
    # package inventory, which carries the full document's SHA256.
    write_attestation_sbom(
        bundle / "sbom.spdx.json", workspace / "sbom.attestation.spdx.json"
    )
    destination = record(bundle, trusted, source)
    record_publication(bundle, trusted, destination)
    publication = read_object(bundle / "publication.json")
    reference = str(publication["reference"])
    predicate = {
        "builder": "local-apple-silicon-mac",
        "qualification": receipt,
        "publication": publication,
        "validation": "GitHub independently repeated comparison and registry read-back",
    }
    (workspace / "provenance.json").write_text(json.dumps(predicate, indent=2) + "\n")
    result = {
        "key": key,
        "source": source,
        "profile": build["profile"],
        "reference": reference,
        "subject": reference.split("@")[0],
        "digest": reference.split("@")[1],
        "bundle": str(bundle),
        "input_id": str(publication["input_id"]),
        "tag": tag,
    }
    (workspace / "prepared.json").write_text(json.dumps(result) + "\n")
    return result


def existing_release(identity: str) -> dict[str, object] | None:
    page = 1
    while True:
        batch = cast(
            list[dict[str, object]],
            gh(
                "GET",
                f"repos/circlesac/runner-images/releases?per_page=100&page={page}",
            ),
        )
        for release in batch:
            if f"<!-- runner-images:qualification:{identity} -->" in str(
                release.get("body")
            ):
                if release.get("prerelease"):
                    raise ValueError("unexpected prerelease for this qualification")
                return release
        if len(batch) < 100:
            return None
        page += 1


def publish_release(root: Path) -> dict[str, str]:
    prepared = read_object(root / "artifacts/release/prepared.json")
    key = str(prepared["key"])
    original = qualification_path(root, key)
    identity = original.name
    # These signed bundles are produced only after the independent hosted checks.
    assets = [
        original / name
        for name in (
            "qualification.json",
            "publication.json",
            "inventory.json",
            "toolset.json",
            "toolchain-check.txt",
            "sbom.spdx.json",
        )
    ]
    workspace = root / "artifacts/release"
    assets.extend(
        workspace / name
        for name in (
            "provenance.json",
            "provenance.sigstore.json",
            "sbom.attestation.spdx.json",
            "sbom.sigstore.json",
        )
    )
    if any(not path.is_file() or not path.stat().st_size for path in assets):
        raise ValueError("release checks/attestations are incomplete")
    if json.loads(
        (workspace / "sbom.attestation.spdx.json").read_text()
    ) != package_sbom(original / "sbom.spdx.json"):
        raise ValueError("attested SBOM differs from the qualified SBOM")
    release = existing_release(identity)
    if release is None:
        tag = str(prepared["tag"])
        version = tag.split("@", 1)[1]
        notes = workspace / "notes.md"
        notes.write_text(
            f"<!-- runner-images:qualification:{identity} -->\n"
            f"Verified macOS 26 image ({prepared['profile']}).\n\n"
            f"```sh\ntart clone {prepared['reference']} example-runner\n```\n\n"
            f"Recipe: `{prepared['source']}`. "
            f"[Qualification](https://github.com/circlesac/runner-images/tree/main/{key}).\n\n"
            "Built on a local Apple Silicon Mac. GitHub repeated the capability "
            "comparison, verified GHCR identity, scanned the guest SBOM and signed "
            "the validation evidence. Registry access follows package permissions.\n"
        )
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                tag,
                "--repo",
                "circlesac/runner-images",
                "--draft",
                "--verify-tag",
                "--title",
                f"macOS 26 {prepared['profile']} {version}",
                "--notes-file",
                str(notes),
                *map(str, assets),
            ],
            cwd=root,
            check=True,
            timeout=600,
        )
        release = existing_release(identity)
        if release is None:
            raise ValueError("release publication could not be read back")
    # A create/upload failure can leave a partially published release. Repair assets
    # on replay before recording success; never mistake its mere existence for success.
    subprocess.run(
        [
            "gh",
            "release",
            "upload",
            str(release["tag_name"]),
            "--repo",
            "circlesac/runner-images",
            "--clobber",
            *map(str, assets),
        ],
        cwd=root,
        check=True,
        timeout=600,
    )
    release = cast(
        dict[str, object],
        gh("GET", f"repos/circlesac/runner-images/releases/{release['id']}"),
    )
    remote_assets = cast(list[dict[str, object]], release["assets"])
    for path in assets:
        expected = "sha256:" + digest(path)
        if not any(
            a.get("name") == path.name and a.get("digest") == expected
            for a in remote_assets
        ):
            raise ValueError("published release assets do not match their checksums")
    if release.get("draft"):
        subprocess.run(
            [
                "gh",
                "release",
                "edit",
                str(release["tag_name"]),
                "--repo",
                "circlesac/runner-images",
                "--draft=false",
            ],
            cwd=root,
            check=True,
            timeout=90,
        )
        release = cast(
            dict[str, object],
            gh("GET", f"repos/circlesac/runner-images/releases/{release['id']}"),
        )
    if release.get("draft") or release.get("prerelease"):
        raise ValueError("release is not publicly published")
    commit = gh("GET", f"repos/circlesac/runner-images/commits/{release['tag_name']}")
    if cast(dict[str, object], commit).get("sha") != prepared["source"]:
        raise ValueError("release tag points to a different source")
    result = {
        "status": "released",
        "input_id": str(prepared["input_id"]),
        "reference": str(prepared["reference"]),
        "tag": str(release["tag_name"]),
        "url": str(release["html_url"]),
        "qualification_sha256": identity,
    }
    (original / "release.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def write_outputs(outputs: dict[str, str]) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        for key, value in outputs.items():
            stream.write(f"{key}={value}\n")
