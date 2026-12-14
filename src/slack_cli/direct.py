"""Prepare a native Mattermost archive for reviewed existing-user DMs only."""
from __future__ import annotations
from collections import defaultdict
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import zipfile
from .cli import converter_dir, digest, inspect, message_lines, read_json


@contextmanager
def reviewed_renderer():
    directory = str(converter_dir())
    sys.path.insert(0, directory)
    try:
        from render import translate, history_body
        from support import timestamp
        yield translate, history_body, timestamp
    finally:
        sys.path.remove(directory)


def load_plan(path):
    plan = json.loads(path.read_text())
    users = plan['users']
    if not isinstance(users, dict):
        raise ValueError('invalid reviewed identity map')
    if not all(re.fullmatch(r'[a-z][a-z0-9._-]{2,63}', u) for u in users.values()):
        raise ValueError('invalid reviewed username')
    if len(set(users.values())) != len(users) or plan['owner_slack_id'] not in users:
        raise ValueError('ambiguous identity map')
    return plan


def participants(c, owner, users):
    kind = c['type']
    if kind not in ('Direct Message', 'Group Direct Message'):
        raise ValueError('DM-only conversion requires an exclusively DM export')
    members = c.get('members') or ([owner, c['user_id']] if kind == 'Direct Message' else [])
    members = set(members)
    if owner not in members or not members <= set(users):
        raise ValueError('unreviewed DM participant')
    if kind == 'Direct Message' and len(members) > 2:
        raise ValueError('invalid direct conversation')
    if kind == 'Group Direct Message' and not 3 <= len(members) <= 8:
        raise ValueError('unsupported group DM size')
    names = sorted(users[u] for u in members)
    return members, names if len(names) > 1 else names * 2


def load_channels(z, plan):
    manifest = read_json(z, 'manifest.json')
    owner, workspace = plan['owner_slack_id'], plan['workspace_id']
    if manifest['workspace']['id'] != workspace or manifest['self']['id'] != owner:
        raise ValueError('archive workspace or owner does not match reviewed map')
    channels, pairs = {}, set()
    for c in read_json(z, 'conversations.json'):
        members, names = participants(c, owner, plan['users'])
        key = tuple(names)
        if key in pairs:
            raise ValueError('duplicate destination DM conversation')
        pairs.add(key)
        channels[c['id']] = members, names
    return channels


def native_post(m, raw, plan, sha, renderer):
    translate, history_body, timestamp = renderer
    users = {uid: {'username': name} for uid, name in plan['users'].items()}
    _, ms = timestamp(m['ts'])
    files = m.get('files', [])
    body, closed, empty = history_body(translate(m['text'], users, {}), m.get('reactions', []), files)
    if len(body) > 16383:
        raise ValueError('message exceeds conservative destination limit')
    metadata = {'version': 1, 'workspace_id': plan['workspace_id'], 'archive_sha256': sha,
                'record_sha256': hashlib.sha256(raw).hexdigest(), 'channel_id': m['channel_id'],
                'ts': m['ts'], 'user_id': m['user_id'],
                'thread_ts': m.get('thread_ts') if m['is_thread_reply'] else None,
                'original_text_sha256': hashlib.sha256(m['text'].encode()).hexdigest(),
                'reaction_observations': m.get('reactions', []), 'reaction_actor_identities_available': False,
                'empty_message_placeholder': empty, 'closed_truncated_code_fence': closed,
                'files': [{'id': f['id'], 'name': f.get('name'), 'available': False} for f in files]}
    return {'user': plan['users'][m['user_id']], 'message': body, 'create_at': ms,
            'props': {'chatapp_slack_import': metadata}}


def collect(z, channels, plan, sha, allow_missing, renderer):
    records, native_keys = defaultdict(dict), set()
    file_count = 0
    for raw in message_lines(z):
        m = json.loads(raw)
        cid, uid, ts = m['channel_id'], m['user_id'], m['ts']
        members, names = channels[cid]
        if uid not in members:
            raise ValueError('message author is not a mapped DM participant')
        files = m.get('files', [])
        if files and not allow_missing:
            raise ValueError('archive has attachment references; explicit text-only approval required')
        file_count += len(files)
        post = native_post(m, raw, plan, sha, renderer)
        key = (tuple(names), post['create_at'], post['message'])
        if key in native_keys:
            raise ValueError('native post identity collision')
        native_keys.add(key)
        records[cid][ts] = (m.get('thread_ts') if m['is_thread_reply'] else None, post)
    return records, file_count


def roots_with_replies(records, names):
    replies = defaultdict(list)
    for ts, (parent, post) in sorted(records.items()):
        if parent:
            if parent not in records or records[parent][0]:
                raise ValueError('missing thread root')
            replies[parent].append(post)
    for ts, (parent, post) in sorted(records.items()):
        if parent:
            continue
        post['channel_members'] = names
        if replies[ts]:
            post['replies'] = replies[ts]
        yield {'type': 'direct_post', 'direct_post': post}


def write_bundle(temp, channels, records):
    with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as z, z.open('import.jsonl', 'w', force_zip64=True) as f:
        def write(row):
            f.write((json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode())
        write({'type': 'version', 'version': 1})
        for _, names in channels.values():
            write({'type': 'direct_channel', 'direct_channel': {'members': names}})
        for cid, (_, names) in sorted(channels.items()):
            for row in roots_with_replies(records[cid], names):
                write(row)


def convert(archive, identities, output, allow_missing_attachments=False):
    if output.exists():
        raise ValueError('output already exists')
    summary, plan = inspect(archive), load_plan(identities)
    with zipfile.ZipFile(archive) as z, reviewed_renderer() as renderer:
        channels = load_channels(z, plan)
        records, files = collect(z, channels, plan, summary['sha256'], allow_missing_attachments, renderer)
    if digest(archive) != summary['sha256']:
        raise ValueError('source archive changed while converting')
    fd, temp = tempfile.mkstemp(prefix='.mattermost-', suffix='.zip', dir=output.parent)
    os.close(fd)
    try:
        write_bundle(temp, channels, records)
        os.link(temp, output)
    finally:
        Path(temp).unlink(missing_ok=True)
    print(json.dumps({'archive': str(output), 'messages': summary['messages'],
                      'conversations': len(channels), 'missing_attachment_references': files}))
