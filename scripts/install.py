#!/usr/bin/env python3
"""Install a portable release; shell code only obtains a verified interpreter."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from bootstrap_install import verify_bundle
from install_runtime import install_python, install_uv, target_platform
from install_state import installation_lock, open_log, prepare_root


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="Install Glide Slack Migration for the current user.")
    parser.add_argument("--no-launch", action="store_true")
    parser.add_argument("--no-shortcuts", action="store_true")
    parser.add_argument("--install-dir", type=Path,
                        default=Path(os.environ.get("SLACK_CLI_INSTALL_DIR", str(Path.home() / ".local/share/glide-slack-cli"))))
    parser.add_argument("--bootstrap-log", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--bootstrap-archive", type=Path, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def say(message, log):
    print(message, flush=True)
    log.write(message + "\n")
    log.flush()


def release_settings(bundle):
    release = json.loads((bundle / "release.json").read_text())
    pins = json.loads((bundle / "bootstrap-pins.json").read_text())
    for field in ("python_version", "uv_version", "pillow_version"):
        if release[field] != pins[field]:
            raise ValueError("Release and runtime version pins disagree.")
    return release, pins


def environment_path(root, release):
    environment = root / "versions" / (release["version"] + "-" + release["wheel_sha256"][:12])
    if environment.is_symlink() or environment.parent.is_symlink():
        raise ValueError("The application environment must not be a symbolic link.")
    complete = environment / ".glide-install-complete"
    if complete.is_file() and complete.read_text().strip() != release["wheel_sha256"]:
        raise ValueError("The existing environment belongs to a different release wheel.")
    return environment


def install_application(bundle, root, release, uv, python, log, shortcuts):
    environment = environment_path(root, release)
    variables = dict(os.environ, UV_CACHE_DIR=str(root / "cache"), UV_NO_PROGRESS="1",
                     UV_PYTHON_INSTALL_BIN="0", UV_PYTHON_DOWNLOADS="never")
    if not (environment / ".glide-install-complete").is_file():
        say("Installing the packaged application and hash-pinned dependencies...", log)
        subprocess.run(
            [str(uv), "--no-config", "venv", "--python", str(python), "--allow-existing", str(environment)],
            env=variables, stdout=log, stderr=log, check=True,
        )
        subprocess.run(
            [str(uv), "--no-config", "pip", "sync", "--python", str(environment / "bin/python"),
             "--require-hashes", "--only-binary", ":all:", "--index-url", "https://pypi.org/simple", "requirements.lock"],
            cwd=bundle, env=variables, stdout=log, stderr=log, check=True,
        )
    subprocess.run(
        [str(environment / "bin/python"), "-I", str(bundle / "bootstrap_install.py"),
         "--bundle", str(bundle), "--root", str(root), "--environment", str(environment),
         "--shortcuts", "1" if shortcuts else "0"],
        stdout=log, stderr=log, check=True,
    )
    return root / "bin/slack-cli"


def install(args, bundle, log):
    verify_bundle(bundle)
    release, pins = release_settings(bundle)
    target = target_platform()
    root = args.install_dir.expanduser()
    prepare_root(root)
    with installation_lock(root):
        say("Preparing the verified private runtime...", log)
        uv = install_uv(root, pins, target, log)
        python = install_python(root, bundle, pins, target, log, args.bootstrap_archive)
        launcher = install_application(bundle, root, release, uv, python, log, not args.no_shortcuts)
    say("Installed. Command: " + str(launcher), log)
    return launcher


def main(argv=None):
    os.umask(0o077)
    args = arguments(argv)
    path, stream = open_log(args.bootstrap_log)
    with stream as log:
        say("Installing Glide Slack CLI. Private log: " + str(path), log)
        try:
            launcher = install(args, SCRIPTS, log)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.write("Installation failed: " + type(exc).__name__ + "\n")
            log.write(str(exc) + "\nexit_code=1\n")
            print("Installation stopped. Existing archives and accounts were preserved. Log: " + str(path), file=sys.stderr)
            return 1
        say("Installation log: " + str(path), log)
        log.write("exit_code=0\n")
    if not args.no_launch:
        os.execv(launcher, [str(launcher), "setup"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
