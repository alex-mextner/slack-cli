"""Export API-visible history with an explicitly authorized Slack OAuth user grant."""
from __future__ import annotations
from datetime import datetime, timezone
from getpass import getpass
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
import zipfile

SCOPES = ['channels:read', 'channels:history', 'groups:read', 'groups:history',
          'im:read', 'im:history', 'mpim:read', 'mpim:history']
METHODS = {'auth.test', 'conversations.list', 'conversations.history',
           'conversations.replies', 'conversations.members'}


def manifest():
    return {'display_information': {'name': 'Slack CLI Migration'}, 'oauth_config': {'scopes': {'user': SCOPES}},
            'settings': {'org_deploy_enabled': False, 'socket_mode_enabled': False,
                         'token_rotation_enabled': False}}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_delay(headers):
    try:
        return max(1, int(headers.get('Retry-After', '60')))
    except ValueError:
        return 60


def checked_response(value, method):
    if not value.get('ok'):
        error = str(value.get('error', 'unknown'))
        if not re.fullmatch('[a-z0-9_]+', error):
            error = 'unknown'
        raise RuntimeError(f'{method}: {error}')
    return value


class Slack:
    def __init__(self, token):
        if not token.startswith('xoxp-') or token.strip() != token:
            raise ValueError('provide authorized Slack user OAuth token, not a bot token, browser token, or cookie')
        self._token = token
        self._opener = build_opener(NoRedirect())

    def call(self, method, **params):
        if method not in METHODS:
            raise ValueError('unsupported read-only method')
        req = Request('https://slack.com/api/' + method + '?' + urlencode(params),
                      headers={'Authorization': 'Bearer ' + self._token, 'Accept': 'application/json',
                               'User-Agent': 'glide-slack-cli/0.1.0'})
        for attempt in range(6):
            try:
                with self._opener.open(req, timeout=90) as response:
                    return checked_response(json.load(response), method)
            except HTTPError as e:
                if e.code != 429 or attempt == 5:
                    raise RuntimeError(f'{method}: HTTP {e.code}') from None
                time.sleep(retry_delay(e.headers))
        raise RuntimeError('rate limit retry budget exhausted')

    def pages(self, method, field, **params):
        cursor, seen = '', set()
        while True:
            kwargs = dict(params)
            if cursor:
                kwargs['cursor'] = cursor
            page = self.call(method, **kwargs)
            rows = page.get(field)
            if not isinstance(rows, list):
                raise ValueError('missing response page data')
            yield from rows
            cursor = page.get('response_metadata', {}).get('next_cursor', '').strip()
            if not cursor:
                if page.get('has_more'):
                    raise RuntimeError(f'{method}: incomplete pagination')
                break
            if cursor in seen:
                raise RuntimeError(f'{method}: repeated pagination cursor')
            seen.add(cursor)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def normalize(cid, row, owner, origin):
    ts, parent = row.get('ts', ''), row.get('thread_ts')
    if not re.fullmatch(r'[0-9]+\.[0-9]{6}', ts):
        raise ValueError('invalid source timestamp')
    author = row.get('user') or row.get('bot_id')
    if not author:
        raise ValueError('message lacks a source identity; refusing silent loss')
    files = [{'id': f['id'], 'name': f.get('name') or f['id'], 'mimetype': f.get('mimetype'),
              'size_rendered': str(f.get('size', ''))} for f in row.get('files', []) if f.get('id')]
    return {'channel_id': cid, 'ts': ts, 'thread_ts': parent if parent != ts else None,
            'is_thread_reply': bool(parent and parent != ts), 'user_id': author, 'text': row.get('text', ''),
            'reactions': [{'name': x['name'], 'count': x['count']} for x in row.get('reactions', [])],
            'files': files, 'permalink': origin + '/archives/' + cid + '/p' + ts.replace('.', ''),
            'slack_raw': row}


def authorized_session(workspace):
    token = os.environ.get('SLACK_USER_TOKEN')
    if not token:
        if not sys.stdin.isatty():
            raise ValueError('official Slack user authorization is not configured; use interactive token prompt')
        token = getpass('Authorized Slack user OAuth token: ')
    api = Slack(token)
    auth = api.call('auth.test')
    if auth.get('team_id') != workspace or not auth.get('user_id'):
        raise ValueError('workspace or authorized user mismatch')
    origin = auth.get('url', '').rstrip('/')
    if not re.fullmatch(r'https://[a-zA-Z0-9-]+\.slack\.com', origin):
        raise ValueError('unexpected workspace origin')
    return api, auth['user_id'], origin


def conversation_members(api, c, owner, scope):
    is_dm, is_group = c.get('is_im'), c.get('is_mpim')
    if scope == 'dm' and not (is_dm or is_group):
        raise ValueError('unexpected non-DM conversation')
    if is_dm:
        return sorted({owner, c['user']}), 'Direct Message'
    members = sorted(set(api.pages('conversations.members', 'members', channel=c['id'], limit=200)))
    if is_group:
        if owner not in members:
            raise ValueError('authorized user is not a group DM participant')
        return members, 'Group Direct Message'
    return members, 'Private Channel' if c.get('is_private') else 'Public Channel'


def history(api, cid, cutoff):
    rows = {}
    for row in api.pages('conversations.history', 'messages', channel=cid, latest=cutoff, limit=100):
        rows[row['ts']] = row
        if row.get('reply_count', 0):
            for reply in api.pages('conversations.replies', 'messages', channel=cid,
                                   ts=row['ts'], latest=cutoff, limit=100):
                rows[reply['ts']] = reply
    return rows


def collect_conversation(api, c, owner, origin, scope, cutoff, stream):
    cid = c['id']
    members, kind = conversation_members(api, c, owner, scope)
    rows = history(api, cid, cutoff)
    observed = set(members)
    replies, refs = 0, 0
    for ts in sorted(rows):
        record = normalize(cid, rows[ts], owner, origin)
        if record['is_thread_reply'] and record['thread_ts'] not in rows:
            raise ValueError('missing thread root')
        observed.add(record['user_id'])
        replies += int(record['is_thread_reply'])
        refs += len(record['files'])
        stream.write((encode(record) + '\n').encode())
    info = {'id': cid, 'name': c.get('name') or cid, 'type': kind, 'user_id': c.get('user'),
            'members': members, 'is_archived': bool(c.get('is_archived')),
            'archive_unique_message_count': len(rows)}
    return info, observed, replies, refs


def conversation_inventory(api, scope):
    types = 'im,mpim' if scope == 'dm' else 'public_channel,private_channel,im,mpim'
    rows = list(api.pages('conversations.list', 'channels', types=types, exclude_archived='false', limit=200))
    if len({c['id'] for c in rows}) != len(rows):
        raise ValueError('duplicate conversation')
    return rows


def write_export(z, api, owner, origin, workspace, scope, cutoff):
    inventory = conversation_inventory(api, scope)
    conversations, observed = [], {owner}
    count, threads, file_refs = 0, 0, 0
    with z.open('slack-archive/messages.jsonl', 'w', force_zip64=True) as stream:
        for c in inventory:
            info, users, replies, refs = collect_conversation(api, c, owner, origin, scope, cutoff, stream)
            conversations.append(info)
            observed.update(users)
            count += info['archive_unique_message_count']
            threads += replies
            file_refs += refs
            print(f'Conversations: {len(conversations)}/{len(inventory)}; messages: {count}', file=sys.stderr)
    z.writestr('slack-archive/users.json', encode([{'id': uid, 'names': [], 'emails': []} for uid in sorted(observed)]))
    z.writestr('slack-archive/conversations.json', encode(conversations))
    data = {'format': 'slack-connector-text-archive', 'format_version': 1,
            'source': 'official Slack Web API (user OAuth)', 'workspace': {'id': workspace, 'domain': origin},
            'self': {'id': owner}, 'generated_at': datetime.now(timezone.utc).isoformat(),
            'snapshot_cutoff_ts': cutoff, 'scope': scope, 'message_count': count, 'thread_replies': threads,
            'conversation_count': len(conversations), 'file_references': file_refs,
            'binary_attachments_downloaded': False,
            'limitations': ['Only API-visible history; attachment references only; no Canvas contents or deleted history.']}
    z.writestr('slack-archive/manifest.json', encode(data))
    return {'messages': count, 'replies': threads, 'conversations': len(conversations), 'file_references': file_refs}


def export(workspace, scope, output):
    if output.exists():
        raise ValueError('output already exists')
    if not re.fullmatch(r'T[A-Z0-9]+', workspace):
        raise ValueError('expected Slack workspace ID')
    if not output.parent.is_dir():
        raise ValueError('output parent directory must exist')
    api, owner, origin = authorized_session(workspace)
    cutoff = f'{time.time():.6f}'
    fd, temp = tempfile.mkstemp(prefix='.slack-export-', suffix='.zip', dir=output.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            report = write_export(z, api, owner, origin, workspace, scope, cutoff)
        os.link(temp, output)
        print(json.dumps({**report, 'archive': str(output)}))
    finally:
        Path(temp).unlink(missing_ok=True)
