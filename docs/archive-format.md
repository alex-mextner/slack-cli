# Slack source archive, version 2

The exporter writes a self-contained ZIP with the root `slack-archive/`. This is a source archive; the native Mattermost converter produces a separate bulk-import archive. Never commit a real source archive, its checkpoint, an identity map, or binary attachments.

## Export API and lifecycle

```python
from pathlib import Path
from slack_cli.exporter import export

report = export(
    "TEXAMPLE1", "all", Path("export-unique-run.zip"),
    token=lambda: authorized_token_provider(),
    progress=lambda event: render_progress(event),
    cancel=cancellation_event,
    resume=True,
    state_dir=Path("private-checkpoint-for-this-run"),
)
```

`scope` is `all` or `dm`. The token is an authorized Slack **user** grant, either a string or a zero-argument provider that handles OAuth rotation. The exporter does not derive credentials from browser storage. The canonical application manifest comes from `auth_config.slack_manifest()`.

The default checkpoint directory is `<output>.work`. It contains a private SQLite database and partial/completed binary files. A checkpoint is bound to workspace, authorizing user, scope, workspace origin, and absolute output path. Each successful API page and its next position are committed together. Retrying the same unfinished output resumes that snapshot; it never mixes another user's DMs into it. The output ZIP does not exist until packaging and attachment hashing finish.

A completed output is create-only. An existing output is refused, so a **new full export must use a new output filename/checkpoint**. A fresh output obtains a fresh creation-time cutoff and walks live history again. Cancelled and failed jobs retain their checkpoint. `ExportCancelled` is a `RuntimeError`; other failures also leave reusable state. An invalidated Slack cursor restarts its page sequence with idempotent source-key upserts.

Progress events include a `stage` and stage-specific counters. Stages are `inventory`, `members`, `history`, `threads`, `reactions`, `users`, `attachments`, `emoji`, `packaging`, `waiting`, and `complete`. File events expose `completed`, `total`, `completed_files`, `total_files`, `file_id`, `bytes`, and `total_bytes` when available. No message text or OAuth secret is emitted.

The return dictionary includes `archive`, the final ZIP `sha256`, `state_dir`, `messages`, `replies`, `conversations`, file counts, `snapshot_cutoff_ts`, `exception_count`, `export_state`, and the complete manifest.

## Exporting explicitly selected conversations

The optional Python argument `channels=["CEXAMPLE1"]`, or repeatable CLI `--channel CEXAMPLE1`, selects exact conversation IDs. IDs are validated, deduplicated and sorted before authorization/checkpoint creation. A selected export reads each conversation through `conversations.info` and then uses the same paginated membership, history, thread, profile, reaction and attachment pipeline as a regular export.

```sh
slack-cli export --scope all --channel CEXAMPLE1 --output selected-conversation.zip
```

Use a fresh output/checkpoint for a supplemental export. Explicit selection is part of its checkpoint binding and appears as `selected_channels` in the manifest. Changing the selected IDs refuses resume. The default full/personal inventory and its existing checkpoint binding are unchanged when no IDs are supplied. `--scope dm` still rejects a selected non-DM; an inaccessible or mismatched explicit ID stops collection instead of falling back to a broader workspace export.

A selected file-comment conversation retains its exact source ID, raw subtype and thread timestamps. Its type and private membership come from the normal conversation APIs; `source_kind: "file_conversation"` is present only when Slack explicitly returns `is_file=true`. No parent document or access list is inferred from names, matching ID suffixes, authors, or a separately shared file. Unavailable memberships stay explicitly unavailable. This supports a small supplemental archive for a known readable conversation omitted by Slack's inventory endpoint, while preserving the same workspace/channel/timestamp source keys for later import.

## Reusing replies already present in history

Some history pages already contain complete threads. Before requesting that thread again, the exporter requires a successful, unrestricted history checkpoint, a consistent root, an exact integer reply count matching unique valid child keys, and a maximum child timestamp exactly equal to the root's latest reply. Every child must belong to the same channel and thread and fall within the persisted snapshot cutoff. Partial pagination, missing or excess replies, unresolved source exceptions, malformed metadata, and uncertain cutoff data take the normal replies API path.

A reused thread receives a `completed_via: "history_cache"` checkpoint with its cutoff, count, latest reply and a hash of the exact child keys. Resume rechecks these checkpoints; changed coverage resets that job and reads it through the API. Existing checkpoints completed through the replies API retain their existing resume behavior. The manifest records `history_thread_cache_count`; a progress event for a reused thread has `stage: "threads"` and `cached: true`.

This avoids redundant reads of content already observed during the history walk. It does not claim an atomic snapshot of subsequent edits, deletions, reactions or memberships. As with the rest of the export, message creation is bounded by the cutoff and other metadata reflects live observations. Attachment verification and the separate reaction/profile collection stages still run.

## Members

| ZIP member | Meaning |
| --- | --- |
| `manifest.json` | Format version, workspace/owner, cutoff, observation interval, exact counts, exceptions summary and limitations |
| `conversations.json` | Source conversation records, membership, archival status and source raw metadata |
| `users.json` | Referenced authors, members, reaction actors and mentions with available Slack profiles and email |
| `messages.jsonl` | One normalized source message per line, including raw Slack observation |
| `attachments.json` | Availability, hash, size and exact ZIP path for every distinct referenced Slack file ID |
| `files/F…/safe-name` | Downloaded bytes, with explicit provenance for rendered representations, deduplicated by Slack file ID |
| `emoji.json` | Custom emoji catalog, aliases and binary metadata |
| `emoji/…` | Custom emoji binary assets when available |
| `exceptions.jsonl` | Explicit unavailable/incomplete source objects; one JSON object per line |
| `revisions.jsonl` | Earlier message observations when source content changed during collection |
| `checksums.json` | SHA-256 of each other uncompressed ZIP member |

Paths in tables above are relative to `slack-archive/`; all `path` fields in metadata include that prefix and name an exact ZIP member. Filenames are sanitized; source display names remain in metadata. Binary files and JSON are streamed during packaging.

## Manifest and completeness

`format` remains `slack-connector-text-archive` for compatibility; `format_version` is `2`. Stable identity is **workspace ID / channel ID / original six-digit-fraction Slack timestamp**. A timestamp must never be rounded for identity matching, even though Mattermost stores millisecond creation times.

`export_state` is one of:

- `complete`: all requested API walks finished without an observed exception.
- `complete_with_exceptions`: the walk finished, but an explicit source object could not be fully represented.

`exception_count`, `exceptions_path`, and `exceptions_by_kind` describe the exception inventory. It is intentionally stored separately to avoid an unbounded manifest. Attachment counts are `attachment_files_total`, `attachment_files_available`, `attachment_files_unavailable`, and `attachment_bytes`. `binary_attachments_downloaded` is true only when every referenced file is available.

Known inaccessible conversations or memberships, unavailable files, incomplete reaction actors, unavailable human profiles/email and unavailable custom emoji are reported. A missing thread root or a before-cutoff reply-count mismatch **fails publication by default** and retains a retryable job; it cannot silently become a successful export on the next run. `allow_partial=True` is an explicit advanced option to preserve such incomplete source material and still carries exceptions.

Inspection can read a version 2 archive explicitly marked `complete_with_exceptions` when missing source roots leave orphan replies. It preserves every reply and reports exact `orphan_thread_count` and `orphan_reply_count`, up to 100 exact channel/reply/root diagnostics, and the number of omitted diagnostic entries. Such a result includes `importable: false`. The strict archive reader used by native import and conversion still rejects `orphan_thread` before preparing or mutating the destination, even when missing attachments are explicitly allowed. No root, membership, or message is invented or discarded. A complete archive or legacy version 1 archive cannot opt into this inspection exception; malformed timestamps and nested threads remain errors. Absence of `importable: false` is not a substitute for normal destination preflight.

No API export can restore material deleted before collection, history hidden by retention, content outside the grant, or arbitrary external file bytes. The cutoff applies to message **creation**; edits, reactions, membership and file metadata are live observations over the export interval. This is not an atomic historical database snapshot.

## Conversation and user records

Conversation records contain `id`, `name`, `type`, `members`, `is_archived`, `topic`, `purpose`, `export_status`, `archive_unique_message_count`, and `slack_raw`. A DM also contains `user_id`. Types are `Public Channel`, `Private Channel`, `Direct Message`, and `Group Direct Message`. Group DMs must contain the authorizing user.

User records preserve original IDs. Human, bot, and anonymous system identities are distinct:

- Human and bot-user records preserve the actual Slack profile, available email, deactivation flag and `slack_raw`.
- Raw `B…` bot authors remain `B…` with `kind: "bot"`; they are never attributed to the exporter.
- An event without any source actor uses `SLACK_SYSTEM` with `kind: "system"`.
- Slack's own users `USLACKBOT` (Slackbot) and `USLACK` (the "Slack" notification user) keep their Slack profile but have `kind: "system"`. Slack lists them as ordinary non-bot users, yet their messages appear in direct conversations they are not members of. An importer applies the same classification to archives that stored them as `human`.
- Unavailable profiles carry `profile_unavailable: true`; an importer must require an explicit identity decision or create a disabled historical identity.

## Message records

Each record contains:

```json
{
  "channel_id": "CEXAMPLE1",
  "ts": "1700000000.000001",
  "thread_ts": null,
  "is_thread_reply": false,
  "user_id": "UEXAMPLE1",
  "text": "Original Slack mrkdwn",
  "reactions": [
    {"name": "thumbsup", "count": 2, "users": ["UEXAMPLE1"], "actors_complete": false}
  ],
  "files": [
    {"id": "FFILE01", "name": "document.pdf", "mimetype": "application/pdf",
     "size": 123, "size_rendered": "123"}
  ],
  "permalink": "https://example.slack.com/archives/CEXAMPLE1/p1700000000000001",
  "slack_raw": {}
}
```

The root has a null normalized `thread_ts`; a reply references the original root timestamp. `text` holds only Slack's own `text` field. Raw metadata remains in `slack_raw`, including blocks, message attachments, edit metadata and bot profiles; the importer renders attachments and blocks from there into the Mattermost post. Counts and observed reaction actor IDs are both preserved. Slack documents that `reactions.get(full=true)` can still return fewer actor IDs than the count; the exporter never invents actors to fill the gap.

## Attachment records

```json
{
  "schema_version": 1,
  "files": [
    {
      "file_id": "FFILE01",
      "name": "document.pdf",
      "mimetype": "application/pdf",
      "available": true,
      "bytes": 123,
      "sha256": "…",
      "path": "slack-archive/files/FFILE01/document.pdf",
      "source_revision": "…",
      "source_size": 123,
      "source_updated": null
    },
    {
      "file_id": "FUNAVAILABLE",
      "name": "remote document",
      "available": false,
      "unavailable_reason": "external_link_not_hosted_by_slack"
    }
  ]
}
```

Every distinct referenced file receives one record. An unavailable record has no fabricated bytes. The exporter re-reads `files.info`, validates source size for ordinary files when provided, hashes downloaded bytes, verifies resumed cache bytes and verifies the same hash while packaging. A partial transfer resumes with Range and If-Range only when it has a matching source revision and ETag.

Slack canvases with the exact source type `mode=quip`, `filetype=quip`, `mimetype=application/vnd.slack-docs` are downloaded as Slack-rendered HTML. The original `source_size` may differ from the rendered bytes. Their attachment record uses an `.html` name and `text/html` MIME type, retains the original fields in `source_metadata`, and records `representation.kind: "slack_canvas_html"`. Actual `bytes` and SHA-256 always describe the archived HTML unchanged.

This exception requires HTTP 200, HTML MIME type, complete Content-Length or native HTTP chunk framing, valid UTF-8, and a complete Slack `quip-canvas-content` renderer envelope. Login forms, interactive error pages, unframed responses and incomplete documents fail. Canvas partials always restart from byte zero; their source size is never used as a completed-download length. Before publication, `files.info` is read again and the source revision/metadata must remain unchanged. A changed revision leaves the checkpoint resumable and does not mark the downloaded representation available. Cached Canvas bytes additionally require this verified representation provenance. Ordinary file size checks are unchanged.

The `representation.limitations` field states that HTML may retain external resource references and represents Slack's rendered document rather than its internal editing format. External web images/assets are not crawled or claimed to be an autonomous visual copy. See Slack's official [Canvas export description](https://slack.com/help/articles/220556107-How-to-read-Slack-data-exports#how-to-view-canvases).

Slack native clips use a separate, narrowly typed representation: `mode=hosted`, `filetype=mp4`, `mimetype=video/mp4`, `subtype=slack_video`, and `is_external=false`. Only the documented `url_private_download` or `url_private` URL is used. Slack may report the original upload size while serving an MP4 rendition with a different size. The exporter first requires a complete 32-byte HTTP range response, valid MP4 signature, strong ETag, and explicit Content-Range total. That total becomes the expected transfer length; generic file size checks are not relaxed.

Every full or resumed clip response must match the proven resource size, MIME type and ETag. Resume is bound to both the source revision and that rendition ETag. Before publishing the bytes, the exporter re-reads `files.info` and repeats the bounded range probe; changed source metadata or a changed rendition stops publication. The original metadata and `source_size` remain separate from actual `bytes` and SHA-256. The record has `representation.kind: "slack_video_mp4"`, HTTP total, ETag, prefix hash, and an explicit limitation: Slack's provided MP4 rendition is not guaranteed to be the original upload. Cached renditions require the same current proof.

Slack credentials are attached only to an HTTPS URL whose parsed host exactly matches the expected Slack file host. Every redirect is checked before another authenticated request is constructed. Remote file URLs are never requested with a Slack token. HTTP 403, deletion, retention, external references and unsupported originals remain explicit unavailable records.

## Custom emoji

`emoji.json` uses `{"schema_version":1,"emoji":[…],"source_catalog":{…}}`.

A binary record contains `name`, `available: true`, `path`, `sha256`, and `bytes`. An alias contains `name`, `alias`, and `available: true` with no binary path. An unavailable asset contains `available: false` and `unavailable_reason`. Only expected Slack CDN HTTPS hosts are fetched, without OAuth credentials. The source URL is part of the cache revision so replacing an emoji cannot reuse an old image.

## Primary API references

- [Conversation history and pagination](https://docs.slack.dev/reference/methods/conversations.history/)
- [Conversation replies and pagination](https://docs.slack.dev/reference/methods/conversations.replies/)
- [Conversation inventory](https://docs.slack.dev/reference/methods/conversations.list/)
- [Explicit conversation metadata](https://docs.slack.dev/reference/methods/conversations.info/)
- [File object and external-file semantics](https://docs.slack.dev/reference/objects/file-object/)
- [Credential routing when downloading files](https://docs.slack.dev/messaging/working-with-files/#downloading-files)
- [User directory](https://docs.slack.dev/reference/methods/users.list/)
- [Reaction actor limitations](https://docs.slack.dev/reference/methods/reactions.get/)
