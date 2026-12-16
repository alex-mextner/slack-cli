"""Finish a verified, private installation without modifying system Python."""
from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import shlex
import sys
import tempfile

MARKER = "# glide-slack-cli-managed-launcher"


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verify_bundle(bundle):
    for line in (bundle / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", 1)
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Unsafe release member")
        path = bundle.joinpath(*relative.parts)
        if path.is_symlink() or not path.is_file() or digest(path) != expected:
            raise ValueError("Release checksum mismatch: " + name)


def write_private(path, text, mode=0o700, *, replace_symlink=False):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() and not replace_symlink:
        raise ValueError("Refusing to replace a symbolic link: " + str(path))
    descriptor, temporary = tempfile.mkstemp(prefix=".glide-install-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def launcher_text(executable):
    return "#!/bin/sh\n" + MARKER + "\nexec " + shlex.quote(str(executable)) + ' "$@"\n'


def validate_current(root):
    current = root / "current"
    if current.exists() or current.is_symlink():
        if not current.is_symlink() or current.resolve().parent != root / "versions":
            raise ValueError("Existing current installation is not a managed environment link")
    temporary = root / (".current-" + str(os.getpid()))
    if temporary.exists() or temporary.is_symlink():
        raise ValueError("An installation switch is already pending")
    return current, temporary


def update_current(root, environment):
    current, temporary = validate_current(root)
    try:
        temporary.symlink_to(environment.relative_to(root), target_is_directory=True)
        os.replace(temporary, current)
    finally:
        temporary.unlink(missing_ok=True)


def _uv_tool_environment(target):
    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME", str(home / ".local/share")))
    tools = Path(os.environ.get("UV_TOOL_DIR", str(data / "uv/tools")))
    expected = (tools / "glide-slack-cli").resolve()
    try:
        resolved = target.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if resolved != expected / "bin" / "slack-cli":
        return None
    return expected


def _owned_uv_command(target):
    environment = _uv_tool_environment(target)
    if environment is None:
        return False
    candidates = environment.glob("lib/python*/site-packages/glide_slack_cli-*.dist-info")
    for metadata in candidates:
        description = metadata / "METADATA"
        entrypoints = metadata / "entry_points.txt"
        if not description.is_file() or not entrypoints.is_file():
            continue
        package = description.read_text(errors="replace")
        commands = entrypoints.read_text(errors="replace").replace(" ", "")
        if "\nName: glide-slack-cli\n" in "\n" + package and "slack-cli=slack_cli.cli:main" in commands:
            return True
    return False


def _owned_launcher(target):
    if target.is_symlink():
        return _owned_uv_command(target)
    if not target.is_file():
        return False
    return MARKER in target.read_text(errors="replace")[:4096]


def user_command(launcher):
    target = Path.home() / ".local" / "bin" / "slack-cli"
    if (target.exists() or target.is_symlink()) and not _owned_launcher(target):
        print("Kept an unrelated slack-cli command. Use " + str(launcher))
        return
    write_private(target, launcher_text(launcher), replace_symlink=target.is_symlink())


def linux_shortcut(launcher):
    escaped = str(launcher).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    text = ("[Desktop Entry]\nType=Application\nName=Glide Slack Migration\n"
            "Comment=Export Slack and import history into Mattermost\n"
            f'Exec="{escaped}" setup\nTerminal=false\nCategories=Network;Utility;\n')
    target = Path.home() / ".local/share/applications/glide-slack-cli.desktop"
    write_private(target, text, mode=0o600)


def mac_shortcut(launcher):
    app = Path.home() / "Applications" / "Glide Slack Migration.app" / "Contents"
    executable = app / "MacOS" / "GlideSlackMigration"
    if executable.exists() and MARKER not in executable.read_text(errors="replace")[:4096]:
        print("Kept an existing application shortcut.")
        return
    write_private(executable, launcher_text(launcher))
    info = {"CFBundleName": "Glide Slack Migration", "CFBundleDisplayName": "Glide Slack Migration",
            "CFBundleIdentifier": "vc.glide.slack-cli", "CFBundleExecutable": "GlideSlackMigration",
            "CFBundlePackageType": "APPL", "CFBundleVersion": version("glide-slack-cli"),
            "LSUIElement": True}
    write_private(app / "Info.plist", plistlib.dumps(info).decode(), mode=0o600)


def optional_shortcuts(launcher):
    try:
        user_command(launcher)
        if sys.platform == "darwin":
            mac_shortcut(launcher)
        elif sys.platform.startswith("linux"):
            linux_shortcut(launcher)
    except (OSError, ValueError) as exc:
        print("Application installed; an optional shortcut could not be updated: " + type(exc).__name__)
        print("Use the verified command: " + str(launcher))


def finish(bundle, root, environment, shortcuts):
    verify_bundle(bundle)
    release = json.loads((bundle / "release.json").read_text())
    if version("glide-slack-cli") != release["version"] or version("Pillow") != release["pillow_version"]:
        raise ValueError("Installed application or dependency version mismatch")
    if ".".join(map(str, sys.version_info[:3])) != release["python_version"]:
        raise ValueError("The pinned private Python runtime is not active")
    root = root.resolve()
    environment = environment.resolve()
    if environment.parent != root / "versions":
        raise ValueError("Environment must be inside this private installation")
    validate_current(root)
    launcher = root / "bin" / "slack-cli"
    write_private(launcher, launcher_text(root / "current" / "bin" / "slack-cli"))
    write_private(root / "Start.command", launcher_text(launcher))
    write_private(root / "Start.sh", launcher_text(launcher))
    write_private(environment / ".glide-install-complete", release["wheel_sha256"] + "\n", mode=0o600)
    update_current(root, environment)
    if shortcuts:
        optional_shortcuts(launcher)
    print("Verified package, runtime, dependency hashes and private launchers.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--environment", type=Path, required=True)
    parser.add_argument("--shortcuts", choices=("0", "1"), default="1")
    args = parser.parse_args()
    finish(args.bundle, args.root, args.environment, args.shortcuts == "1")


if __name__ == "__main__":
    main()
