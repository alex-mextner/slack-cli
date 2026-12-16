"""Download and install hash-pinned uv and CPython without system changes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit

from bootstrap_install import digest


def target_platform():
    system, machine = platform.system(), platform.machine().lower()
    machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    suffix = {"Linux": "unknown-linux-gnu", "Darwin": "apple-darwin"}.get(system)
    if machine not in ("x86_64", "aarch64") or suffix is None:
        raise ValueError("Use Linux glibc or macOS on x86_64/ARM64.")
    return machine + "-" + suffix


def python_spec(bundle, target, version):
    specs = json.loads((bundle / "python-downloads.json").read_text())
    matches = [row for row in specs.values()
               if target + "-install_only_stripped.tar.gz" in row["url"]
               and ".".join(str(row[key]) for key in ("major", "minor", "patch")) == version]
    if len(matches) != 1:
        raise ValueError("The release has no unambiguous pinned Python for this platform.")
    return matches[0]


def download(spec, destination, log):
    url, expected = spec["url"], spec["sha256"]
    if urlsplit(url).scheme != "https" or len(expected) != 64:
        raise ValueError("Invalid runtime download pin.")
    log.write("Downloading verified public artifact from " + urlsplit(url).hostname + "\n")
    log.flush()
    if shutil.which("curl"):
        command = ["curl", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
                   "--tlsv1.2", "--retry", "2", "--connect-timeout", "20", "--max-time", "300",
                   "--max-filesize", "536870912", "--user-agent", "glide-slack-cli/0.2.0",
                   "--output", str(destination), url]
    elif shutil.which("wget"):
        command = ["wget", "--https-only", "--tries=3", "--timeout=60",
                   "--user-agent=glide-slack-cli/0.2.0", "-O", str(destination), url]
    else:
        raise ValueError("Install curl or wget, then run this same launcher again.")
    subprocess.run(command, stdout=log, stderr=log, check=True)
    verify_archive(destination, expected)


def verify_archive(path, expected):
    if path.is_symlink() or not path.is_file() or digest(path) != expected:
        raise ValueError("Runtime archive checksum mismatch.")


def private_child(root, name):
    directory = root / name
    if directory.is_symlink():
        raise ValueError("Runtime directories must not be symbolic links.")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    return directory


def install_uv(root, pins, target, log):
    directory = private_child(root, "bootstrap")
    binary = directory / ("uv-" + pins["uv_version"])
    checksum = binary.with_name(binary.name + ".sha256")
    if binary.is_symlink() or checksum.is_symlink():
        raise ValueError("The cached bootstrap must not be a symbolic link.")
    if binary.is_file() and checksum.is_file():
        if digest(binary) == checksum.read_text().strip():
            return binary
    with tempfile.TemporaryDirectory(prefix=".uv-", dir=directory) as temporary:
        work = Path(temporary)
        archive = work / "uv.tar.gz"
        download(pins["uv_artifacts"][target], archive, log)
        with tarfile.open(archive, "r:gz") as compressed:
            member = compressed.getmember("uv-" + target + "/uv")
            if not member.isfile():
                raise ValueError("The verified bootstrap did not contain a regular executable.")
            with compressed.extractfile(member) as source, (work / "uv").open("xb") as output:
                shutil.copyfileobj(source, output)
        (work / "uv").chmod(0o700)
        checksum.write_text(digest(work / "uv") + "\n")
        checksum.chmod(0o600)
        os.replace(work / "uv", binary)
    return binary


def verify_python(executable, version, log):
    result = subprocess.run(
        [str(executable), "-I", "-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))"],
        capture_output=True, text=True, check=True, timeout=30,
    )
    if result.stdout.strip() != version:
        raise ValueError("The private Python runtime does not match the release pin.")
    log.write("Verified private Python " + version + "\n")


def _publish_python(directory, destination, archive, expected):
    with tempfile.TemporaryDirectory(prefix=".python-", dir=directory) as temporary:
        work = Path(temporary)
        with tarfile.open(archive, "r:gz") as compressed:
            compressed.extractall(work, filter="data")
        runtime = work / "python"
        executable = runtime / "bin/python3"
        if not executable.is_file() or not executable.resolve().is_relative_to(runtime.resolve()):
            raise ValueError("The pinned Python archive has no private interpreter.")
        (runtime / ".glide-runtime-complete").write_text(expected + "\n")
        os.replace(runtime, destination)


def install_python(root, bundle, pins, target, log, bootstrap_archive=None):
    spec = python_spec(bundle, target, pins["python_version"])
    directory = private_child(root, "python")
    destination = directory / ("runtime-" + pins["python_version"] + "-" + target + "-" + spec["sha256"][:12])
    marker = destination / ".glide-runtime-complete"
    if destination.is_symlink():
        raise ValueError("The private Python runtime must not be a symbolic link.")
    if destination.exists():
        if not marker.is_file() or marker.is_symlink() or marker.read_text().strip() != spec["sha256"]:
            raise ValueError("An unverified runtime occupies this installation path.")
    else:
        with tempfile.TemporaryDirectory(prefix=".download-", dir=directory) as temporary:
            archive = bootstrap_archive or Path(temporary) / "python.tar.gz"
            if bootstrap_archive:
                verify_archive(archive, spec["sha256"])
            else:
                download(spec, archive, log)
            _publish_python(directory, destination, archive, spec["sha256"])
    executable = destination / "bin/python3"
    verify_python(executable, pins["python_version"], log)
    return executable
