#!/usr/bin/env python3
"""Build a portable Linux/macOS bundle with public bootstrap artifacts pinned by hash."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def source_identity(repo):
    commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                            text=True, timeout=10, check=True).stdout.strip()
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=normal"],
                            capture_output=True, text=True, timeout=10, check=True).stdout
    return {"source_commit": commit, "source_dirty": bool(status.strip())}


def snapshot_source(repo, target, public_config):
    target.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(repo / name, target / name)
    shutil.copytree(repo / "src", target / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    if public_config:
        sys.path.insert(0, str(repo / "src"))
        from slack_cli.auth_discovery import validate_public_settings
        data = json.loads(public_config.read_text())
        canonical = {"schema_version": 1, **validate_public_settings(data)}
        write_json(target / "src/slack_cli/assets/public-apps.json", canonical)
    inputs = [(str(path.relative_to(target)), digest(path)) for path in sorted(target.rglob("*")) if path.is_file()]
    return hashlib.sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()


def build_wheel(source, output, log):
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("Release building requires uv; end-user bundles install their own verified bootstrap.")
    environment = dict(os.environ, SOURCE_DATE_EPOCH="315532800")
    subprocess.run([uv, "--no-config", "build", "--wheel", "--out-dir", str(output)], cwd=source,
                   env=environment, stdout=log, stderr=log, check=True)
    wheels = list(output.glob("glide_slack_cli-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError("Expected exactly one application wheel")
    return wheels[0]


def copy_runtime_files(repo, bundle):
    shutil.copy2(repo / "install.sh", bundle / "install.sh")
    for name in ("Start.command", "Start.sh", "bootstrap_install.py", "install.py", "install_state.py", "install_runtime.py"):
        shutil.copy2(repo / "scripts" / name, bundle / name)
    for name in ("Start.command", "Start.sh", "install.sh"):
        (bundle / name).chmod(0o755)
    shutil.copy2(repo / "config/python-downloads.json", bundle / "python-downloads.json")
    shutil.copy2(repo / "config/bootstrap-pins.json", bundle / "bootstrap-pins.json")
    write_python_bootstrap(bundle)
    shutil.copy2(repo / "docs/installation.md", bundle / "INSTALL.md")


def write_python_bootstrap(bundle):
    pins = json.loads((bundle / "bootstrap-pins.json").read_text())
    versions = json.loads((bundle / "python-downloads.json").read_text())
    lines = []
    for target in sorted(pins["uv_artifacts"]):
        matches = [row for row in versions.values()
                   if target + "-install_only_stripped.tar.gz" in row["url"]
                   and ".".join(str(row[key]) for key in ("major", "minor", "patch")) == pins["python_version"]]
        if len(matches) != 1:
            raise ValueError("Expected one pinned bootstrap Python for " + target)
        row = matches[0]
        lines.append(target + "\t" + row["sha256"] + "\t" + row["url"])
    (bundle / "python-bootstrap.tsv").write_text("\n".join(lines) + "\n")


def write_locks(bundle, wheel, release, pins):
    wheel_copy = bundle / "wheels" / wheel.name
    wheel_copy.parent.mkdir()
    shutil.copy2(wheel, wheel_copy)
    requirements = [f"./wheels/{wheel.name} --hash=sha256:{digest(wheel)}",
                    "pillow==" + pins["pillow_version"] + " " + " ".join(
                        "--hash=sha256:" + value for value in pins["pillow_wheel_hashes"])]
    (bundle / "requirements.lock").write_text("\n".join(requirements) + "\n")
    (bundle / "bootstrap.tsv").write_text("".join(
        name + "\t" + value["sha256"] + "\n" for name, value in sorted(pins["uv_artifacts"].items())))
    (bundle / "release.tsv").write_text("".join(
        name + "\t" + str(release[name]) + "\n"
        for name in ("version", "uv_version", "python_version", "wheel_sha256")))
    write_json(bundle / "release.json", release)


def checksum_members(bundle):
    paths = [path for path in sorted(bundle.rglob("*")) if path.is_file() and path.name != "SHA256SUMS"]
    (bundle / "SHA256SUMS").write_text("".join(
        digest(path) + "  " + str(path.relative_to(bundle)) + "\n" for path in paths))


def archive_info(info):
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    return info


def archives(bundle, output):
    tar_path = output / (bundle.name + ".tar.gz")
    with tar_path.open("wb") as stream:
        with gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                archive.add(bundle, arcname=bundle.name, filter=archive_info)
    zip_path = output / (bundle.name + ".zip")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(str(Path(bundle.name) / path.relative_to(bundle)))
                info.create_system = 3
                info.external_attr = path.stat().st_mode << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, path.read_bytes())
    return [tar_path, zip_path]


def build(repo, output, public_config, log):
    pins = json.loads((repo / "config/bootstrap-pins.json").read_text())
    metadata = tomllib.loads((repo / "pyproject.toml").read_text())
    version = metadata["project"]["version"]
    identity = source_identity(repo)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="slack-cli-release-") as temporary:
        work = Path(temporary)
        source_digest = snapshot_source(repo, work / "source", public_config)
        write_json(work / "source/src/slack_cli/assets/build-info.json",
                   {"version": version, "source_snapshot_sha256": source_digest, **identity})
        wheel = build_wheel(work / "source", work / "wheel", log)
        bundle = work / ("glide-slack-cli-" + version + "-portable")
        bundle.mkdir(mode=0o700)
        copy_runtime_files(repo, bundle)
        release = {"version": version, "uv_version": pins["uv_version"], "python_version": pins["python_version"],
                   "pillow_version": pins["pillow_version"], "wheel": wheel.name, "wheel_sha256": digest(wheel),
                   "source_snapshot_sha256": source_digest, "platforms": sorted(pins["uv_artifacts"]), **identity}
        write_locks(bundle, wheel, release, pins)
        checksum_members(bundle)
        result = archives(bundle, output)
    (output / "SHA256SUMS").write_text("".join(digest(path) + "  " + path.name + "\n" for path in result))
    write_json(output / "release-build.json", release)
    return [{"path": str(path), "sha256": digest(path), "bytes": path.stat().st_size} for path in result]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    parser.add_argument("--public-config", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    descriptor, name = tempfile.mkstemp(prefix="slack-cli-release-build-", suffix=".log")
    print("Release build log: " + name, file=sys.stderr)
    with os.fdopen(descriptor, "w", encoding="utf-8") as log:
        log.write(json.dumps({"stage": "start", "at": time.time()}) + "\n")
        try:
            result = build(Path(__file__).resolve().parents[1], args.output_dir.absolute(), args.public_config, log)
        except Exception as exc:
            log.write(json.dumps({"stage": "failed", "error_type": type(exc).__name__}) + "\n")
            print("Release build failed; see " + name, file=sys.stderr)
            return 1
        log.write(json.dumps({"stage": "complete", "artifacts": result}) + "\n")
    print(json.dumps({"artifacts": result, "log": name}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
