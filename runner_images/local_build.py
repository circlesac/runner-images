"""One local invocation builds/uploads; the hosted release workflow finishes it."""

import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import cast
from urllib.parse import quote

from runner_images.qualification import digest, read_object
from runner_images.rebuild import input_id
from runner_images.release import oneup_command, release_tag


def invoke(
    command: list[str], root: Path, env: dict[str, str], *, output: bool = False
) -> str:
    process = subprocess.Popen(
        command,
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE if output else None,
    )
    try:
        stdout, _ = process.communicate()
    except KeyboardInterrupt:
        # The terminal already signals the foreground process group. Do not
        # send a second signal or kill a child running its cleanup/finally.
        while True:
            try:
                process.communicate()
                break
            except KeyboardInterrupt:
                continue
        raise
    except BaseException:
        process.kill()
        process.wait()
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, stdout)
    return stdout.strip() if output else ""


def consume_release(
    root: Path, profile: str, receipt: Path, env: dict[str, str]
) -> None:
    """Run an explicitly registered, host-local consumer after publication."""
    config = Path(env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"))
    hook = config / "runner-images" / "circlesac" / profile / "after-release.json"
    if not hook.exists():
        return
    command: object = json.loads(hook.read_text())
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and arg for arg in cast(list[object], command))
    ):
        raise ValueError("after-release.json must contain a nonempty command array")
    invoke([*cast(list[str], command), str(receipt.parent.resolve())], root, env)


def remove_local_images(root: Path, profile: str, env: dict[str, str]) -> None:
    """Delete this checkout's stopped local images once a release is verified.

    GHCR holds the released image, so the local copy is redundant. Only images
    this checkout built (they have a bundle under artifacts/tart) are eligible;
    bundles stay as diagnostics. Another factory's images, running images and
    the active journal's unfinished image are never touched. Failure only warns:
    the release is already complete.
    """
    try:
        journal = root / "artifacts/rebuild.json"
        state = read_object(journal) if journal.exists() else {}
        pending = None if state.get("done") else state.get("image")
        name = re.compile(rf"macos-26-{re.escape(profile)}-local-[0-9a-f]{{32}}")
        machines = cast(
            list[dict[str, object]],
            json.loads(
                invoke(["tart", "list", "--format", "json"], root, env, output=True)
            ),
        )
        for machine in machines:
            image = str(machine.get("Name"))
            if (
                machine.get("State") == "stopped"
                and name.fullmatch(image)
                and image != pending
                and (root / "artifacts/tart" / image).is_dir()
            ):
                try:
                    invoke(["tart", "delete", image], root, env)
                    print(f"Deleted local image {image}; GHCR holds the release.")
                except (OSError, subprocess.CalledProcessError) as error:
                    print(f"Warning: could not delete local image {image}: {error}")
    except Exception as error:  # Cleanup must never fail a completed release.
        print(f"Warning: local image cleanup skipped: {error}")


def rebuild(root: Path, profile: str) -> None:
    if profile not in ("xcode", "xcode-android"):
        raise ValueError("unknown image profile")
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("run the issue command on an Apple Silicon Mac")
    (root / "artifacts").mkdir(exist_ok=True)
    with (root / "artifacts/rebuild.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        perform(root, profile)


def perform(root: Path, profile: str) -> None:
    env = dict(os.environ)
    env["GH_TOKEN"] = invoke(
        ["gh", "auth", "token", "--hostname", "github.com"], root, env, output=True
    )
    env["TART_REGISTRY_PASSWORD"] = env["GH_TOKEN"]
    env["TART_REGISTRY_USERNAME"] = invoke(
        ["gh", "api", "user", "--jq", ".login"], root, env, output=True
    )
    journal = root / "artifacts/rebuild.json"
    state = read_object(journal) if journal.exists() else {}

    def save() -> None:
        temporary = journal.with_suffix(".tmp")
        temporary.write_text(json.dumps(state) + "\n")
        temporary.replace(journal)

    if state.get("released_receipt") and not state.get("done"):
        receipt = root / str(state["released_receipt"])
        released = read_object(receipt)
        if released.get("status") != "released" or released.get(
            "qualification_sha256"
        ) != digest(receipt.parent / "qualification.json"):
            raise ValueError("released qualification receipt is mismatched")
        consume_release(root, profile, receipt, env)
        state["done"] = True
        save()
        remove_local_images(root, profile, env)
        print(f"Release adoption completed: {released['url']}")
        return

    # Refresh only before uploading/recording a candidate. Once publication has
    # started, finish that immutable candidate before considering newer inputs.
    unpublished = (
        bool(state)
        and not state.get("recorded")
        and not (
            root / "artifacts/tart" / str(state.get("image")) / "publication.json"
        ).exists()
    )
    if not state or state.get("done") or unpublished:
        if invoke(["git", "status", "--porcelain"], root, env, output=True):
            raise ValueError("isolated build checkout has uncommitted source changes")
        previous_inputs = state.get("input_id") or input_id(root, profile)
        invoke(["git", "fetch", "origin", "main", "--tags"], root, env)
        invoke(["git", "checkout", "-B", "main", "origin/main"], root, env)
        desired = input_id(root, profile)
        if not (unpublished and not state.get("done") and previous_inputs == desired):
            if unpublished and not state.get("done"):
                recovery = root / "artifacts/recovery" / uuid.uuid4().hex
                recovery.mkdir(parents=True)
                shutil.copy2(journal, recovery / "rebuild.json")
            state = {}
        for path in (root / f"qualifications/tart/{profile}").glob("*/release.json"):
            released = read_object(path)
            if (
                released.get("status") == "released"
                and released.get("input_id") == desired
            ):
                if released.get("qualification_sha256") != digest(
                    path.parent / "qualification.json"
                ):
                    raise ValueError("released qualification receipt is mismatched")
                state = {"done": False, "released_receipt": str(path.relative_to(root))}
                save()
                consume_release(root, profile, path, env)
                state["done"] = True
                save()
                remove_local_images(root, profile, env)
                print(f"Already released: {released['url']}")
                return
        if not state:
            # Fail before the expensive VM build if the finalizer is not activated.
            invoke(
                [
                    "gh",
                    "workflow",
                    "view",
                    "release-tart.yml",
                    "--repo",
                    "circlesac/runner-images",
                    "--ref",
                    "main",
                    "--yaml",
                ],
                root,
                env,
                output=True,
            )
            state = cast(
                dict[str, object],
                {
                    "input_id": desired,
                    "image": f"macos-26-{profile}-local-{uuid.uuid4().hex}",
                    "source": invoke(
                        ["git", "rev-parse", "HEAD"], root, env, output=True
                    ),
                },
            )
            save()
    source = str(state["source"])
    image = str(state["image"])
    bundle = root / "artifacts/tart" / image
    if not (bundle / "qualification.json").exists():
        # A failed build keeps diagnostics. Its next attempt gets a fresh name.
        if bundle.exists():
            image = f"macos-26-{profile}-local-{uuid.uuid4().hex}"
            state["image"] = image
            bundle = root / "artifacts/tart" / image
            save()
        invoke(["git", "checkout", "-B", "main", source], root, env)
        while True:
            machines = cast(
                list[dict[str, object]],
                json.loads(
                    invoke(["tart", "list", "--format", "json"], root, env, output=True)
                ),
            )
            if sum(m.get("State") == "running" for m in machines) < 2:
                break
            print("Waiting for a free macOS VM slot…", flush=True)
            time.sleep(30)
        invoke(
            [
                "bash",
                "macos/build-image.sh",
                image,
                "ghcr.io/cirruslabs/macos-tahoe-xcode:latest",
                profile,
            ],
            root,
            env,
        )
    if not (bundle / "publication.json").exists():
        invoke(["git", "checkout", "-B", "main", source], root, env)
        invoke(["python3", "scripts/publish-candidate.py", str(bundle)], root, env)
    identity = digest(bundle / "qualification.json")
    qualification = f"qualifications/tart/{profile}/{identity}"
    if not state.get("recorded"):
        pending = root / qualification
        if pending.exists():
            # A failed validation/commit can leave only our generated directory.
            # Preserve it outside the source tree before replaying this stage.
            recovery = root / "artifacts/recovery" / uuid.uuid4().hex
            recovery.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(pending), recovery)
        invoke(["git", "checkout", "-B", "main", source], root, env)
        # Use the existing gh session for Git too; never change global config.
        invoke(
            [
                "git",
                "-c",
                "credential.helper=",
                "-c",
                "credential.helper=!gh auth git-credential",
                "config",
                "--local",
                "credential.https://github.com.helper",
                "!gh auth git-credential",
            ],
            root,
            env,
        )
        invoke(
            [
                "bash",
                "scripts/commit-qualification.sh",
                str(bundle),
                "main",
                "--require-publication",
            ],
            root,
            env,
        )
        state["recorded"] = True
        save()
    if not state.get("tag"):
        # Tag here with the maintainer's login: GITHUB_TOKEN cannot create a ref
        # at a source whose workflow files differ from main's, which happens
        # whenever main's workflows change during a build.
        invoke(["git", "fetch", "origin", "--tags", "--force"], root, env)
        version_file = root / "artifacts/release-version.go"
        version_file.write_text('package release\nconst Version = "0.0.0"\n')
        state["tag"] = release_tag(
            profile,
            invoke(
                oneup_command(profile, version_file),
                root,
                env,
                output=True,
            ),
        )
        save()
    tag = str(state["tag"])
    if not state.get("tagged"):
        try:
            invoke(
                [
                    "gh",
                    "api",
                    "--method",
                    "POST",
                    "repos/circlesac/runner-images/git/refs",
                    "-f",
                    f"ref=refs/tags/{tag}",
                    "-f",
                    f"sha={source}",
                ],
                root,
                env,
                output=True,
            )
        except subprocess.CalledProcessError as error:
            # A replay after a lost response finds its own tag; anything else fails.
            existing = invoke(
                [
                    "gh",
                    "api",
                    f"repos/circlesac/runner-images/git/ref/tags/{quote(tag)}",
                    "--jq",
                    ".object.sha",
                ],
                root,
                env,
                output=True,
            )
            if existing != source:
                raise ValueError(
                    f"release tag {tag} points to a different commit"
                ) from error
        state["tagged"] = True
        save()
    title = f"Release Tart {qualification}"

    def find_run() -> dict[str, object] | None:
        runs = cast(
            list[dict[str, object]],
            json.loads(
                invoke(
                    [
                        "gh",
                        "run",
                        "list",
                        "--repo",
                        "circlesac/runner-images",
                        "--workflow",
                        "release-tart.yml",
                        "--branch",
                        "main",
                        "--event",
                        "workflow_dispatch",
                        "--limit",
                        "100",
                        "--json",
                        "databaseId,displayTitle,status,conclusion",
                    ],
                    root,
                    env,
                    output=True,
                )
            ),
        )
        return next((run for run in runs if run.get("displayTitle") == title), None)

    run = find_run()
    failed = None
    if (
        run is not None
        and run.get("status") == "completed"
        and run.get("conclusion") != "success"
    ):
        # Dispatch again instead of rerunning: a rerun replays the failed run's
        # workflow revision and misses fixes merged since.
        failed = run["databaseId"]
        run = None
    if run is None:
        if not state.get("dispatched") or failed is not None:
            invoke(
                [
                    "gh",
                    "workflow",
                    "run",
                    "release-tart.yml",
                    "--repo",
                    "circlesac/runner-images",
                    "--ref",
                    "main",
                    "-f",
                    f"tag={tag}",
                    "-f",
                    f"qualification={qualification}",
                ],
                root,
                env,
            )
            state["dispatched"] = True
            save()
        deadline = time.monotonic() + 120
        while run is None and time.monotonic() < deadline:
            time.sleep(2)
            run = find_run()
            if run is not None and run["databaseId"] == failed:
                run = None
        if run is None:
            raise TimeoutError(
                "release was requested; rerun the same issue command to reconnect"
            )
    run_id = str(run["databaseId"])
    invoke(
        [
            "gh",
            "run",
            "watch",
            run_id,
            "--repo",
            "circlesac/runner-images",
            "--exit-status",
        ],
        root,
        env,
    )
    # A successful Actions run alone is insufficient: read its durable receipt.
    invoke(["git", "fetch", "origin", "main"], root, env)
    invoke(["git", "checkout", "-B", "main", "origin/main"], root, env)
    receipt = root / qualification / "release.json"
    released = read_object(receipt)
    if (
        released.get("status") != "released"
        or released.get("qualification_sha256") != identity
    ):
        raise ValueError("published release receipt is missing or mismatched")
    state["released_receipt"] = str(receipt.relative_to(root))
    save()
    consume_release(root, profile, receipt, env)
    state["done"] = True
    save()
    remove_local_images(root, profile, env)
    print(
        f"Release and issue reconciliation completed: https://github.com/circlesac/runner-images/actions/runs/{run_id}"
    )
