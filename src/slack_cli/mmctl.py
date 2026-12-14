"""Install and invoke the exact native client without exposing credentials in argv."""

from __future__ import annotations
import contextlib
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from .migration_common import require, private_directory, digest_file, save_json

# Release artifacts retrieved from the publisher over HTTPS, 2026-12-14.
# Both archive and extracted executable pins are checked on every installation.
BUILDS = {
    "12.1.1": {
        "linux_amd64": (
            "tar",
            "346deb023b042d45feea272fb778aba50ca4b6444fbf222e7bd7bdffe165da62",
            "e492e0137df0f1f5252bd07b97f2b269e0cc795e59f5ad765060173e1af9ce20",
        ),
        "linux_arm64": (
            "tar",
            "8e84c493032f3b2104602dd068abb95f9201dd811d6d8bb44d230aec0fc58d09",
            "8a344dab1f69d856c1b4c80ea23ba47a385df5c046e5012e443324ea20daa391",
        ),
        "darwin_amd64": (
            "tar",
            "159db3b391790fd6caff640ddb62ca4b0b163c5e76b9dd6dac6c329c5214c4f8",
            "08321c3735a8fb907d6ece44ea8227cf19f432cdc38594d42ed8fc2a7d790704",
        ),
        "darwin_arm64": (
            "tar",
            "2b984bea58cc222691832e95c4b5ddcf4bf6dad97b8cd33a7f40d71cbee4a7aa",
            "ce71a35fbf445b5dcc78291ab03116fc9e479a20d89f4c5ba75f0d57b322e997",
        ),
        "windows_amd64": (
            "zip",
            "fc076db420980e2e2ac94525aaf07857ab23b410e7e264a189604acf94dec878",
            "67626de8dbb23a97ba406ed2a91a1b3b348f811f0d82914242b7a63736144476",
        ),
    }
}


def host_platform():
    machine = platform.machine().lower()
    architecture = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine, machine)
    return platform.system().lower() + "_" + architecture


def ensure_mmctl(version, cache=None, progress=None):
    version = str(version).lstrip("v").split("-")[0]
    build = BUILDS.get(version, {}).get(host_platform())
    require(
        build is not None,
        "mmctl_version_not_pinned",
        version=version,
        platform=host_platform(),
    )
    suffix, archive_sha, binary_sha = build
    root = (
        private_directory(cache or Path.home() / ".cache/glide-slack-cli/mmctl")
        / version
        / host_platform()
    )
    private_directory(root)
    executable = root / ("mmctl.exe" if os.name == "nt" else "mmctl")
    if executable.exists() and digest_file(executable) == binary_sha:
        return executable
    if progress:
        progress(
            {
                "stage": "mmctl",
                "message": "Installing verified Mattermost client " + version,
                "status": "running",
            }
        )
    with tempfile.TemporaryDirectory(dir=root) as work:
        archive = Path(work) / ("release." + suffix)
        url = (
            "https://releases.mattermost.com/mmctl/v"
            + version
            + "/"
            + host_platform()
            + "."
            + suffix
        )
        with (
            urllib.request.urlopen(url, timeout=120) as source,
            archive.open("wb") as target,
        ):
            shutil.copyfileobj(source, target, 1024 * 1024)
        require(digest_file(archive) == archive_sha, "mmctl_download_digest_mismatch")
        binary = Path(work) / "mmctl"
        _extract_binary(archive, suffix, binary)
        require(digest_file(binary) == binary_sha, "mmctl_binary_digest_mismatch")
        binary.chmod(0o700)
        os.replace(binary, executable)
    result = subprocess.run(
        [str(executable), "version"],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    require(
        re.search(r"Version:\s*" + re.escape(version) + r"\b", result.stdout),
        "mmctl_version_mismatch",
    )
    return executable


def _extract_binary(archive, suffix, destination):
    if suffix == "zip":
        with (
            zipfile.ZipFile(archive) as z,
            z.open("mmctl") as source,
            destination.open("wb") as target,
        ):
            shutil.copyfileobj(source, target)
    else:
        with tarfile.open(archive) as t:
            member = t.getmember("mmctl")
            require(member.isfile(), "mmctl_invalid_archive")
            with t.extractfile(member) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target)


def json_values(raw):
    decoder, cursor, result = json.JSONDecoder(), 0, []
    while cursor < len(raw):
        while cursor < len(raw) and raw[cursor].isspace():
            cursor += 1
        if cursor == len(raw):
            break
        value, cursor = decoder.raw_decode(raw, cursor)
        result.extend(value if isinstance(value, list) else [value])
    return result


def read_validation_summary(raw):
    require(
        "skipping online checks" not in raw.lower(), "validation_online_checks_skipped"
    )
    values = [
        value
        for value in json_values(raw)
        if isinstance(value, dict) and "errors" in value
    ]
    require(len(values) == 1, "validation_summary_missing")
    summary = values[0]
    require(
        type(summary.get("total_lines")) is int and summary["total_lines"] > 0,
        "validation_summary_invalid",
    )
    require(
        summary["errors"] is None or isinstance(summary["errors"], list),
        "validation_summary_invalid",
    )
    return summary


def validation_summary(raw):
    summary = read_validation_summary(raw)
    require(not summary["errors"], "validation_failed", errors=len(summary["errors"] or []))
    return summary


class Mmctl:
    def __init__(
        self,
        binary,
        origin=None,
        access_token=None,
        username="slack-cli",
        local_socket=None,
        reports=None,
        *,
        validation_client=None,
        identities=None,
        server_version=None,
    ):
        self.binary, self.origin, self.token = str(binary), origin, access_token
        self.username, self.local_socket = username, local_socket
        self.reports = private_directory(reports) if reports else None
        self.validation_client, self.identities = validation_client, identities
        self.server_version, self.validation_receipt = server_version, None

    @contextlib.contextmanager
    def _credentials(self):
        with tempfile.TemporaryDirectory(prefix="slack-cli-mmctl-") as temporary:
            config = Path(temporary) / "config"
            if not self.local_socket:
                save_json(
                    config,
                    {
                        "slack-cli": {
                            "name": "slack-cli",
                            "username": self.username,
                            "authToken": self.token,
                            "authMethod": "T",
                            "instanceUrl": self.origin,
                            "active": True,
                        }
                    },
                )
            yield config

    def run(self, arguments, timeout=300):
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("MMCTL_", "MM_"))
        }
        with self._credentials() as config:
            flags = ["--json", "--disable-pager", "--strict"]
            if self.local_socket:
                flags.append("--local")
                environment["MMCTL_LOCAL_SOCKET_PATH"] = str(self.local_socket)
            else:
                flags.extend(["--config", str(config)])
            result = subprocess.run(
                [self.binary, *flags, *arguments],
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        if self.reports:
            name = "mmctl-" + "-".join(arguments[:2]) + ".json"
            save_json(
                self.reports / name,
                {
                    "returncode": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                },
            )
        require(
            result.returncode == 0,
            "mmctl_command_failed",
            command=arguments[:2],
            report=str(self.reports or ""),
        )
        return result.stdout

    def validate(self, archive):
        before = digest_file(archive)
        summary = read_validation_summary(self.run(
            ["import", "validate", str(archive), "--check-server-duplicates=false"]
        ))
        assessment = {"status": "passed", "native_errors": len(summary["errors"] or []),
                      "unresolved_errors": 0, "bundle_sha256": before}
        if summary["errors"]:
            assessment.update(self._existing_reference_assessment(summary, archive))
        require(digest_file(archive) == before, "native_bundle_changed")
        if self.reports:
            report = self.reports / "mmctl-validation-assessment.json"
            assessment["report"] = str(report)
            save_json(report, {"native_summary": summary, "assessment": assessment})
        self.validation_receipt = assessment
        return assessment

    def _existing_reference_assessment(self, summary, archive):
        from .mmctl_compat import verify_existing_references
        client = self.validation_client
        require(client is not None and self.identities is not None, "validation_failed",
                errors=len(summary["errors"]))
        require(client.origin == self.origin and client.token == self.token
                and client.native_socket == self.local_socket, "validation_failed",
                reason="validation_destination_mismatch")
        proof = verify_existing_references(summary, archive, client, self.identities,
                                           server_version=self.server_version, binary=self.binary)
        return {"status": "verified_existing_references", "compatibility": proof}

    def process(self, name, local=False):
        arguments = [
            "import",
            "process",
            str(name),
            "--workers",
            "1",
            "--extract-content=false",
        ]
        if local:
            arguments.append("--bypass-upload")
        values = [
            v
            for v in json_values(self.run(arguments, timeout=120))
            if isinstance(v, dict) and v.get("id")
        ]
        require(len(values) == 1, "native_job_response_ambiguous")
        return values[0]
