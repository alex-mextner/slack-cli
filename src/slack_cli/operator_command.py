"""The server-import command printed for the operator of the managed ChatApp server."""
from __future__ import annotations

import shlex

# sudo runs its command with its own secure_path, which has no per-user directory, so a
# bare `sudo slack-cli` is "command not found" for the portable installation. The
# operator's shell expands $HOME to their own home before sudo starts, and the installer
# always places the launcher at this path.
LAUNCHER = '"$HOME/.local/bin/slack-cli"'


# The operator's copy is not where the member's is, so a command shown before a verified
# transfer names no path of the member's computer.
UNTRANSFERRED = "/path/on/the/server/slack-archive.zip"
UNTRANSFERRED_NOTE = ("Replace " + UNTRANSFERRED + " with the archive's location on the server. "
                      "After a verified transfer the command names the received file.")


def server_import_command(archive, team, *flags):
    """A paste-ready `sudo LAUNCHER server-import ARCHIVE --team TEAM [FLAGS]`."""
    return " ".join(
        ["sudo", LAUNCHER, "server-import", shlex.join([str(archive), "--team", team, *flags])]
    )
