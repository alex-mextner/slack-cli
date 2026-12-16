"""What earlier runs of this tool created on a destination, kept by the tool itself.

The bulk importer makes every channel before any post and records no creator for them, so a
run that stops half way leaves channels that look exactly like those of any other import. The
run therefore writes down which channels its job was about to create, and the next run for the
same archive adopts a channel with no post of that archive only if this record, which no member
can write, says it is one of them.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path

from .migration_common import canonical, save_json


class Ledger:
    def __init__(self, directory, destination):
        self.directory, self.destination = Path(directory), destination

    def _path(self, source, team):
        binding = {"destination": self.destination, "team": team, "workspace_id": source.workspace,
                   "archive_sha256": source.sha256}
        return self.directory / ("created-" + hashlib.sha256(canonical(binding).encode()).hexdigest()[:24] + ".json")

    def _runs(self, source, team):
        try:
            runs = json.loads(self._path(source, team).read_text())["runs"]
            return [run for run in runs if type(run["job_created_at"]) is int and isinstance(run["channels"], list)]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def created(self, source, team):
        """The channels earlier runs for this archive created here, each with when its job began.

        Anything unreadable or malformed vouches for nothing.
        """
        try:
            return [{**channel, "job_created_at": run["job_created_at"]}
                    for run in self._runs(source, team) for channel in run["channels"]]
        except TypeError:
            return []

    def record(self, source, team, job_id, job_created_at, channels):
        runs = self._runs(source, team)
        runs.append({"job_id": job_id, "job_created_at": job_created_at, "channels": channels})
        save_json(self._path(source, team), {"runs": runs})
