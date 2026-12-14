from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
from collections import Counter

PREFIX = 'slack-archive/'
MAX_LINE = 16 * 1024 * 1024


def digest(path):
    with open(path, 'rb') as f:
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
        return h.hexdigest()


def converter_dir():
    path = os.environ.get('SLACK_CLI_CONVERTER_DIR')
    if not path:
        raise ValueError('set SLACK_CLI_CONVERTER_DIR to the reviewed chatapp-slack-import source directory')
    directory = Path(path).resolve(strict=True)
    for name in ('convert.py', 'render.py', 'support.py'):
        if not (directory / name).is_file():
            raise ValueError('incomplete converter directory')
    return directory


def read_json(z, name):
    info = z.getinfo(PREFIX + name)
    if info.file_size > MAX_LINE:
        raise ValueError('oversized metadata')
    return json.loads(z.read(info))


def message_lines(z):
    info = z.getinfo(PREFIX + 'messages.jsonl')
    if info.file_size > 1024**3:
        raise ValueError('oversized message inventory')
    with z.open(info) as f:
        while raw := f.readline(MAX_LINE + 1):
            if len(raw) > MAX_LINE:
                raise ValueError('oversized message')
            yield raw


def message_inventory(z):
    counts = Counter()
    keys, parents = set(), set()
    replies = 0
    for raw in message_lines(z):
        row = json.loads(raw)
        key = (row['channel_id'], row['ts'])
        if key in keys:
            raise ValueError('duplicate source message')
        keys.add(key)
        counts[key[0]] += 1
        if row['is_thread_reply']:
            replies += 1
            parents.add((key[0], row['thread_ts']))
    if parents - keys:
        raise ValueError('missing thread root')
    return counts, replies


def validate_inventory(m, conv, counts):
    if sum(counts.values()) != m['message_count']:
        raise ValueError('message count mismatch')
    ids = {x['id'] for x in conv}
    if len(ids) != len(conv) or set(counts) - ids:
        raise ValueError('conversation inventory mismatch')
    for x in conv:
        if counts[x['id']] != x['archive_unique_message_count']:
            raise ValueError('conversation message count mismatch')


def inspect(path):
    with zipfile.ZipFile(path) as z:
        for name in ('manifest.json', 'conversations.json', 'users.json', 'messages.jsonl'):
            if z.namelist().count(PREFIX + name) != 1:
                raise ValueError('missing or duplicate member: ' + name)
        m = read_json(z, 'manifest.json')
        if m.get('format') != 'slack-connector-text-archive' or m.get('format_version') != 1:
            raise ValueError('unsupported archive')
        conv = read_json(z, 'conversations.json')
        counts, replies = message_inventory(z)
        validate_inventory(m, conv, counts)
        return {'sha256': digest(path), 'messages': sum(counts.values()), 'replies': replies,
                'conversations': dict(Counter(x['type'] for x in conv)), 'source': m.get('source'),
                'binary_attachments_downloaded': m.get('binary_attachments_downloaded', False)}


def parser():
    p = argparse.ArgumentParser(prog='slack-cli')
    p.add_argument('--version', action='version', version='slack-cli 0.1.0')
    s = p.add_subparsers(dest='command', required=True)
    a = s.add_parser('inspect', help='validate and summarize a local source ZIP')
    a.add_argument('archive', type=Path)
    s.add_parser('convert', help='run installed reviewed full-workspace converter')
    a = s.add_parser('export', help='export with explicitly authorized Slack user API access')
    a.add_argument('--workspace', required=True, help='expected Slack workspace ID')
    a.add_argument('--scope', choices=('all', 'dm'), required=True)
    a.add_argument('--output', type=Path, required=True, help='new private archive ZIP')
    a = s.add_parser('dm-import', help='convert personal DM archive to existing-user Mattermost bulk ZIP')
    a.add_argument('--archive', required=True, type=Path)
    a.add_argument('--identities', required=True, type=Path)
    a.add_argument('--output', required=True, type=Path)
    a.add_argument('--allow-missing-attachments', action='store_true')
    s.add_parser('manifest', help='print read-only Slack app manifest')
    return p


def full_convert(args):
    installed = shutil.which('chatapp-slack-import')
    command = [installed] if installed else [sys.executable, str(converter_dir() / 'convert.py')]
    return subprocess.call([*command, *args])


def main(argv=None):
    os.umask(0o077)
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv and argv[0] == 'convert':
            return full_convert(argv[1:])
        ns = parser().parse_args(argv)
        if ns.command == 'inspect':
            print(json.dumps(inspect(ns.archive), ensure_ascii=False, indent=2))
        elif ns.command == 'manifest':
            from .exporter import manifest
            print(json.dumps(manifest(), indent=2))
        elif ns.command == 'export':
            from .exporter import export
            export(ns.workspace, ns.scope, ns.output)
        elif ns.command == 'dm-import':
            from .direct import convert
            convert(ns.archive, ns.identities, ns.output, ns.allow_missing_attachments)
        return 0
    except (ValueError, OSError, RuntimeError, KeyError, zipfile.BadZipFile) as e:
        print(f'slack-cli: {e}', file=sys.stderr)
        return 1

if __name__ == '__main__':
    raise SystemExit(main())
