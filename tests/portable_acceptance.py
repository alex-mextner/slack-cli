"""Native macOS portable-release acceptance, executed only on the hosted CI runner."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def preserve_stage_log(name, output, evidence):
    (evidence / (name + ".log")).write_text(output)
    prefix = "Glide Slack CLI installation log: "
    for line in output.splitlines():
        if line.startswith(prefix):
            source = Path(line.removeprefix(prefix))
            if source.is_file() and not source.is_symlink() and source.name.startswith("slack-cli-install."):
                shutil.copy2(source, evidence / (name + "-installer.log"))


def run_stage(name, command, evidence, *, environment=None, timeout=360):
    try:
        result = subprocess.run(command, env=environment, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        preserve_stage_log(name, output.decode(errors="replace") if isinstance(output, bytes) else output, evidence)
        raise
    preserve_stage_log(name, result.stdout, evidence)
    if result.returncode:
        raise RuntimeError(name + " failed with exit code " + str(result.returncode))
    return result.stdout


def bootstrap_environment(work):
    commands = work / "system-commands"
    commands.mkdir(mode=0o700)
    for name in ("awk", "curl", "dirname", "gzip", "mktemp", "rm", "sh", "shasum", "tar", "uname"):
        executable = shutil.which(name)
        if not executable:
            raise RuntimeError("The hosted runner is missing " + name)
        (commands / name).symlink_to(executable)
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("PYTHON", "UV_")) and key not in ("VIRTUAL_ENV", "CONDA_PREFIX")}
    environment["PATH"] = str(commands)
    for name in ("python", "python3", "uv"):
        if shutil.which(name, path=environment["PATH"]):
            raise AssertionError("The fresh installation can see a preinstalled " + name)
    return environment


def unpack_bundle(archive, work, expected_commit):
    sums = (archive.parent / "SHA256SUMS").read_text().splitlines()
    expected = dict(line.split("  ", 1)[::-1] for line in sums)[archive.name]
    if digest(archive) != expected:
        raise AssertionError("Portable archive checksum mismatch")
    with tarfile.open(archive, "r:gz") as source:
        source.extractall(work / "unpacked", filter="data")
    bundles = list((work / "unpacked").glob("glide-slack-cli-*-portable"))
    if len(bundles) != 1:
        raise AssertionError("Expected one portable bundle")
    bundle = bundles[0]
    release = json.loads((bundle / "release.json").read_text())
    if release["source_commit"] != expected_commit or release["source_dirty"]:
        raise AssertionError("The release must come from the exact clean CI commit")
    if digest(bundle / "wheels" / release["wheel"]) != release["wheel_sha256"]:
        raise AssertionError("Portable wheel checksum mismatch")
    return bundle, release


def installed_probe(cache):
    from importlib.metadata import version
    from importlib.resources import files
    from PIL import Image
    from slack_cli.mmctl import BUILDS, ensure_mmctl, host_platform

    image = io.BytesIO()
    Image.new("RGBA", (2, 2), (10, 20, 30, 255)).save(image, format="PNG")
    image.seek(0)
    with Image.open(image) as decoded:
        assert decoded.getpixel((0, 0)) == (10, 20, 30, 255)
    binary = ensure_mmctl("12.1.1", cache=cache)
    result = subprocess.run([str(binary), "version"], capture_output=True, text=True, check=True, timeout=20)
    assert re.search(r"Version:\s*12\.1\.1\b", result.stdout)
    assert digest(binary) == BUILDS["12.1.1"][host_platform()][2]
    return {"python": platform.python_version(), "pillow": version("Pillow"),
            "application": version("glide-slack-cli"), "platform": host_platform(),
            "mmctl_version": "12.1.1", "mmctl_sha256": digest(binary),
            "build": json.loads(files("slack_cli").joinpath("assets/build-info.json").read_text())}


def verify_installed(root, release, evidence, stage, expected_platform):
    output = run_stage(stage + "-runtime", [str(root / "current/bin/python"), "-I", str(Path(__file__).resolve()),
                       "--probe", "--cache", str(root / "mmctl")], evidence, timeout=180)
    actual = json.loads(output)
    expected = {"python": release["python_version"], "pillow": release["pillow_version"],
                "application": release["version"], "platform": expected_platform, "mmctl_version": "12.1.1"}
    for key, value in expected.items():
        if actual[key] != value:
            raise AssertionError("Installed " + key + " does not match the release")
    for key in ("source_commit", "source_dirty", "source_snapshot_sha256"):
        if actual["build"][key] != release[key]:
            raise AssertionError("Installed source identity does not match the release")
    version = run_stage(stage + "-launcher", [str(root / "Start.command"), "--version"], evidence, timeout=30)
    if release["version"] not in version:
        raise AssertionError("The native launcher did not run the installed release")
    for path, mode in ((root, 0o700), (root / ".install.lock", 0o600),
                       (root / "current/.glide-install-complete", 0o600), (root / "bin/slack-cli", 0o700)):
        if path.stat().st_mode & 0o777 != mode:
            raise AssertionError("Unexpected private installation permissions: " + path.name)
    return actual


def exercise(archive, expected_commit, evidence, expected_platform):
    architecture = {"darwin_arm64": "arm64", "darwin_amd64": "x86_64"}.get(expected_platform)
    if (os.environ.get("GITHUB_ACTIONS") != "true" or architecture is None
            or (platform.system(), platform.machine()) != ("Darwin", architecture)):
        raise RuntimeError("This native acceptance requires the declared hosted macOS architecture")
    with tempfile.TemporaryDirectory(prefix="slack-cli-portable-ci-") as temporary:
        work = Path(temporary)
        environment = bootstrap_environment(work)
        bundle, release = unpack_bundle(archive, work, expected_commit)
        root = work / "application"
        command = ["/bin/sh", str(bundle / "Start.command"), "--no-launch", "--no-shortcuts", "--install-dir", str(root)]
        first = run_stage("fresh-install", command, evidence, environment=environment)
        if "Preparing verified Python" not in first:
            raise AssertionError("The no-preinstalled-Python bootstrap was not exercised")
        actual = verify_installed(root, release, evidence, "fresh", expected_platform)
        previous = (root / "current").resolve()
        run_stage("repeat-install", command, evidence, environment=environment)
        verify_installed(root, release, evidence, "repeat", expected_platform)
        if (root / "current").resolve() != previous or len(list((root / "versions").iterdir())) != 1:
            raise AssertionError("A repeat installation did not preserve the verified environment")
        return {"status": "passed", "fresh_install": True, "preinstalled_python_visible": False,
                "repeat_install": True, "archive_sha256": digest(archive), **actual}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--expected-commit")
    parser.add_argument("--expected-platform", choices=("darwin_amd64", "darwin_arm64"))
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.probe:
        print(json.dumps(installed_probe(args.cache)))
        return 0
    if args.archive is None or args.evidence is None or not args.expected_commit or not args.expected_platform:
        parser.error("--archive, --evidence, --expected-commit and --expected-platform are required")
    args.evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
    result = {"status": "failed", "source_commit": args.expected_commit}
    try:
        result = exercise(args.archive.resolve(), args.expected_commit, args.evidence, args.expected_platform)
    except Exception as exc:
        result.update(error_type=type(exc).__name__, error=str(exc))
        raise
    finally:
        (args.evidence / "acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
