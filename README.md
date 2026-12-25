# Slack CLI for Glide

Export the history visible to your Slack account and migrate it into Mattermost. The package contains the exporter, a browser setup window, native Mattermost conversion, a verified `mmctl` installer, and a managed server import command.

The repository is private. A portable release bundle can be handed to another person; running that received bundle does not require access to this repository or another source checkout. Each person signs in with their own Slack and Mattermost accounts. Credentials stay in their own private local profile.

## Start

Unpack the portable bundle, run its installer, then start:

```sh
slack-cli
```

The setup window has **Sign in to Slack** and **Sign in to Mattermost** buttons. Login uses each service's normal authorization page, a local callback, PKCE, and a single-use state value. A workspace operator registers the public OAuth applications once; public application IDs can be bundled with the utility. See [installation and account setup](docs/installation.md), [application registration](config/), and [archive format](docs/archive-format.md).

Source installation requires Python 3.11 or newer:

```sh
python3 -m venv ~/.local/share/glide-slack-cli-source/venv
~/.local/share/glide-slack-cli-source/venv/bin/pip install .
~/.local/share/glide-slack-cli-source/venv/bin/slack-cli
```

The portable installer prepares its own user-local Python environment. It installs the image decoder used to validate custom emoji and downloads the exact supported `mmctl` release when an import needs it. `mmctl` archive and executable SHA256 values are checked before execution. The current native target is Mattermost **12.1.1**.

## Export

The browser window defaults to personal conversations. Select all conversations for a full export of the conversations your account can access.

```sh
slack-cli login slack
slack-cli export --workspace TXXXXXXXX --scope all --output ~/Downloads/slack-all.zip
slack-cli export --workspace TXXXXXXXX --scope dm --output ~/Downloads/slack-personal.zip
slack-cli inspect ~/Downloads/slack-all.zip
```

The archive includes public and private channels accessible to the authorized account, direct and group conversations, message timestamps, authors, replies, observed reactions, downloaded attachment bytes, custom emoji and source metadata. Slack-rendered Canvas HTML and native video clip renditions carry explicit provenance and retain their original source metadata. It preserves exact Slack source keys independently of Mattermost's millisecond timestamps.

Exports save private checkpoints next to the output. An interruption retains pagination and file progress. Re-running the same command resumes that checkpoint. Without `--output` the file name comes from the workspace, the scope and the selected conversations, so that holds for a command that names no file too; a finished archive keeps its name and the next export gets the next number. A **new export** uses a new output path and a new snapshot cutoff; an existing archive is never overwritten.

One archive may hold up to 500,000 messages and 512 MiB of message data; attachments do not count. A run holds the history in memory (measured with 200,000 messages: 1.1 GiB for the preview, 1.7 GiB for the import; about 4.5 GiB at the limit), so a larger archive is refused with `archive_messages_too_large` before its messages are read. Split a larger workspace with repeated `--channel ID` options and import the archives one after another.

Slack can withhold deleted files, externally hosted files, history outside account access or retention, and some reaction actors. The archive records those limitations and unavailable items. A partial export is explicitly marked; it cannot silently become a complete archive. Tokens are sent only to the intended Slack API or permitted Slack file host.

## Import into Mattermost

Sign in, preview the plan, and confirm it in the setup window. Existing users are matched through reviewed mappings. An exact email match is only a proposal, because anyone who handled an archive can edit the emails in it: the preview lists every author matched to an existing account (a deactivated one too) only by the archive's email, and nothing is imported until you confirm those matches (the checkbox in the window, or `--confirm-identity-matches`) or name the accounts in an identity map. People the archive would add to a private channel that already exists are listed the same way (`private_channel_additions`) and need their own confirmation (a second checkbox, or `--confirm-private-channel-additions`), because a member of a private channel reads all of its history; a channel the import creates needs none. A channel an earlier import made is adopted without a post of this archive in it only if the importing administrator made it, or the archive has no messages for that conversation. Missing authors become disabled historical accounts with a placeholder address (`<id>.<workspace>@slack-import.invalid`), never their real email, so signing up later with that address is not blocked; the address the archive gives is listed in the preview as `archive_email`; existing account passwords, roles, authentication methods and locale are not rewritten.

```sh
slack-cli login mattermost --server https://chat.glide.vc
slack-cli import ~/Downloads/slack-all.zip --server https://chat.glide.vc --dry-run
slack-cli import ~/Downloads/slack-all.zip --server https://chat.glide.vc --plan-digest DIGEST_FROM_THE_PREVIEW
```

Without `--dry-run` and `--plan-digest` the command prints the preview and imports nothing. The import runs only for the `plan_digest` of a preview you reviewed, and only if the archive and the destination still produce exactly that plan.

Native historical imports require a Mattermost system administrator. A regular user's preview produces an operator handoff command and preserves the local archive. Connecting an ordinary Mattermost account does not grant administrative import privileges.

The utility prepares a self-contained native ZIP, validates the final native `mmctl` summary, uploads using resumable bounded chunks, starts a native import job, waits for its terminal result, and reads back imported posts. It verifies source keys, author identities, timestamps, thread roots, conversation access, observed reaction actors, and required file bytes. Custom emoji use names scoped to the Slack workspace and original image content; existing global emoji images are preserved. The importer reads back every expected emoji image and verifies its SHA256. Receipts say which dimensions were checked and retain any source exceptions.

A repeat reconciles Slack workspace/channel/timestamp keys against destination posts. Destination history uses timestamp-bound cursors, preserving complete groups of posts with the same millisecond timestamp while avoiding moving page offsets. Unchanged posts retain their native IDs. An existing post keeps the author it was imported with; when Slack has re-attributed that message since, the preview lists it under `source_author_changes`. Later replies and recovered attachments enrich existing history. Content changes are represented in the preview. The managed maintenance route can update historical content in place with a private before-image journal. A remote import defers those changes and reports them while importing independent new history.

Every custom emoji is stored in Mattermost under a name of its own, `slack_WORKSPACE_NAME_DIGEST`, and imported messages use that name, so an emoji your team already has is neither used nor changed. A Slack name must consist of 1 to 64 lowercase Latin letters, digits, dashes, underscores or plus signs; any other name stops the import and is shown, never renamed silently. A different image already stored under the import's name stops it too.

Bot output that Slack keeps outside a message's text is part of the imported post. Each attachment follows the text as an `Attachment:` block holding its pretext, linked title, text, fields and footer, plus any blocks inside it; Slack's fallback text is used only when an attachment has nothing else. A link preview of a URL already in the message is skipped unless nothing else would show. Block-kit blocks (sections, headers, context, images, buttons and rich text) are written out only for a message with no text of its own. Added attachment or block content never pushes a post past Mattermost's 16,383-character limit: what does not fit is cut at a line or word boundary and followed by a notice stating how much was omitted, while the complete content stays in the source archive. A message whose own text is longer than the limit is cut the same way, with its reactions and file names kept, instead of stopping the whole import: the preview lists such messages as `truncated_messages` (how many, how many characters are omitted, and which), the receipt keeps that list, and each such post records `omitted_characters`. When not even the notice fits beside the text and the footers, the added content is dropped without one and `omitted_characters` still records it. The limit is the server's own (`MaxPostSize`) when it states one, else 16,383. The `[Empty message in Slack archive]` placeholder appears only when a message has no text, attachment, block content, files or reactions.

Missing source attachment bytes block import by default. The window offers an explicit option to accept the documented gaps. The equivalent CLI flag is `--allow-missing-attachments`; its receipt remains marked with exceptions. A message longer than the post limit of the destination is cut with a notice and listed in the receipt as `truncated_messages`; an import that cut any is marked with exceptions too, and the window says how many messages and how many characters were left out.

## Operator import on the managed ChatApp server

Danny can export his own conversations and give the archive to the authorized operator. The same installed utility runs on the ChatApp server:

```sh
sudo /path/to/slack-cli server-import /private/path/slack-personal.zip
sudo /path/to/slack-cli server-import /private/path/slack-personal.zip --execute --plan-digest DIGEST_FROM_THE_PREVIEW
```

The first command previews without stopping the service and prints the plan's `plan_digest`. `--execute` requires that digest: it refuses to start unless the plan is the one that was reviewed, and the import inside the maintenance window must produce the same plan again. It also refuses with `native_import_in_progress`, before ChatApp is stopped, while the running service has an import job pending or in progress: stopping the service would kill that job half way. The check is made once the plan and confirmations are in order and again immediately before the stop, so a job another administrator starts while the native client is being prepared is still seen; the service lock does not cover the public import route, so a job submitted in the last instant before the stop cannot be excluded. Authors matched to an existing account (a deactivated one too) only by the archive's email also need `--confirm-identity-matches`, or an `--identities` row naming the account; people added to private channels that already exist also need `--confirm-private-channel-additions`. The operator command uses the service’s existing declared owner credential through an ordinary loopback login, validates the administrator identity, and logs that temporary session out when finished. Native mmctl uses the managed local socket, and the client is the matching `mmctl` of the managed ChatApp runtime when that file is root-owned, read-only and byte-identical to the pinned official release for the server's exact version (no network is needed); otherwise the pinned official release is downloaded and verified. The client is chosen, and checked against the compatibility proof the maintenance window will run, before ChatApp is stopped: an unavailable or unverifiable client ends the command with ChatApp untouched; data and image verification use authenticated API routes. Execution validates the source and destination before maintenance, stops the ChatApp service through its managed backup hook, verifies the new database archive and matching filesystem snapshot, and starts an isolated loopback import process. Its private file ceiling is 512 MiB. Notification delivery is disabled in that process, and so are plugins: no plugin hook sees the historical posts the import writes or edits. A dropped SSH session or closed terminal does not stop a running import: it finishes, restores ChatApp and writes its receipt (`operator-receipt.json`, also for a run that failed). Ctrl+C or SIGTERM stops the import once, at a point where stopping is safe; further interrupts are ignored until ChatApp is running again, so a second Ctrl+C cannot leave the service stopped. The wait for the native job is bounded only generously. On the public service a wait that runs out, or that loses its connection for good after retrying the status poll for several minutes, leaves the job running and writes `pending.json` beside the plan, plus a `pending-*.json` marker for the destination (server and team). Any later import there refuses with `native_import_in_progress`, before the plan is compared, while that job or any other import job of the server is in progress, whatever the archive, the plan or the operator; the marker is retired once the job has ended. Only an interrupt by the person running the import cancels a job. On the maintenance route a wait that runs out cancels the job and waits for Mattermost to acknowledge it before the private server shuts down, because that server would take a running job with it; the command then reports `native_import_timed_out`, ChatApp is restored, and the failed `operator-receipt.json` names the job and its state. Messages imported so far are kept and the same import continues from them. The serving service and its previously active backup timer are restarted in cleanup, including failed imports. The host is never rebooted.

An import that stops part way leaves channels that Mattermost already made, empty and carrying this archive's marker, and a purpose can be written by any member, so the next run does not guess which of them are its own. The preview lists each as an `adoption_candidates` row (ID, name, team, privacy, creator, whether it is archived and why nothing vouches for it), with its creation time and post count beside the reviewed plan. Execution refuses with `channel_adoption_unconfirmed` unless exactly the listed channels are confirmed: `--confirm-channel-adoption ID` for each, or `all`, or the checkboxes in the window. To refuse a channel, preview again with `--decline-channel ID`: it stays untouched and the conversation gets a channel of its own; pass the same option with `--execute`. While an import job is still running on the server, `native_import_in_progress` comes first, because that job has made channels that look the same: wait for it and leave its channels alone. A channel is used without asking when it already holds a post of this archive, when the importing administrator made it, or when the archive has no messages for that conversation, so a run that got as far as posting continues in its own channels.

The operator stages a private, root-owned read-only copy of the archive before preview. Preview and execution use those same bytes and the same in-memory identity map. The archive is untrusted input, so it is parsed and its images decoded (only PNG, GIF and JPEG are ever tried) in a separate worker process that has given up root for good, in the preview as well as in the execution: it replaces its real, effective and saved user and group IDs with the dedicated ChatApp service account's, clears its supplementary groups, verifies that root cannot be regained, closes every descriptor the command held (the service lock included), and hands its result back as plain JSON. The same worker downloads and runs the native client, so no downloaded program ever runs with root's real ID. Root keeps only staging, the service lock, the service actions and the files that must belong to the service account. A single service lock covers every state directory, so separate commands cannot overlap maintenance. The temporary source copy is removed during cleanup; the server runtime directory needs free space for that copy. Import working files and receipts are written as the dedicated ChatApp service user. A successful run then removes its native bundle and the client it downloaded from its run directory, keeping the receipts, plans, reports and the server log (the receipt lists what was removed); a failed run keeps everything for diagnosis.

The public upload configuration is preserved. This path handles archives larger than the public upload limit without changing that public limit. An individual source file larger than the private maintenance ceiling is a reported limitation, not silently truncated data.

This command targets the managed ChatApp service layout. Other Mattermost installations use the authenticated remote import flow or adapt an operator deployment through their own managed configuration.

## Existing identity maps and offline conversion

A reviewed mapping can be passed with `--identities /private/path/identities.json`:

```json
{
  "workspace_id": "TEXAMPLE1",
  "owner_slack_id": "UOWNER01",
  "users": {
    "UOWNER01": "owner",
    "UMEMBER1": "member"
  }
}
```

The earlier reconciled list-form identity map is also supported: `users` (or the whole file) may be a list of objects with `slack_id` and `username`, or `slack_user_id` and `target_username`. Explicit target user IDs are checked against the current destination. A username that does not exist is an error, so a misspelling cannot create a new account that receives someone's history; to have a disabled historical account created with that username, add `"new": true` to its row.

An offline existing-user DM bundle can be prepared without contacting Mattermost:

```sh
slack-cli dm-import --archive slack-personal.zip \
  --identities identities.json --output mattermost-personal.zip
```

This requires an explicit complete mapping and does not run the import. Groups with more than eight members require the full import preview so the operator can review the private-channel fallback and its exact membership; offline conversion rejects those groups. The normal `import` and `server-import` commands automate native validation, execution and verification.

## Private state and diagnostics

Authorization profiles are private files under `~/.config/glide-slack-cli`. Export checkpoints and archive files are private. Native plans, upload checkpoints and import receipts are under `~/.local/state/glide-slack-cli/imports`, bound to the source archive and destination identity. Operator maintenance runs keep their receipts and before-image journals in the managed service state directory.

Every CLI command prints a private temporary log path at startup and completion. Logs contain stages, counts and sanitized errors. They omit tokens and authorization headers. Native diagnostic reports can contain private source identifiers and are stored with the import receipt rather than printed into shared logs.

## Validation and provenance

CI installs the built package in a clean environment and runs the regression suite. A separate disposable native Mattermost 12.1.1/PostgreSQL 17 acceptance job checks initial import, attachment hashes, custom emoji, exact private/direct access, disabled historical accounts, repeat identity stability, a later thread reply, an in-place source edit through the native local socket, unchanged file IDs and passwords, and an administrator importing a direct conversation they do not belong to.

The browser layout is captured from the synthetic acceptance fixture: [desktop setup](docs/screenshots/setup-desktop.png) and [mobile setup](docs/screenshots/setup-mobile.png). These screenshots contain synthetic accounts and archive names.

The Slack Markdown renderer and managed maintenance design preserve behavior from the earlier reviewed `chatapp-slack-import` package in Glide infrastructure. They are packaged here with regression coverage. Runtime operation does not depend on that checkout.

Release completion requires the recorded reviews and green native acceptance results. Live workspace authorization and source completeness are reported separately from synthetic fixture coverage.

## Tests

From the repository root, with the package installed (`pip install .` or `pip install -e .`), run the regression suite:

```sh
python -m unittest discover -s tests -p 'test_*.py'
```

CI runs the same command against the installed wheel in a clean environment. The suite uses synthetic fixtures only and needs no external services, credentials, or converter checkout.

## Membership effects

The import preview lists each missing active channel membership and the native audit notice Mattermost will record when it is added. Joining a destination team also follows that team's configured default public-channel membership rules; those effects appear in the same preview. These notices describe the migration-time membership action. Historical messages retain their original authors and timestamps.

Archived Slack conversations are imported as archived Mattermost channels: their history is kept, but Mattermost does not add members to an archived channel, so none is added and their access is not verified. The preview lists them under `archived_channels`; unarchive a channel in Mattermost and add its members there if people should see it. Existing account passwords, authentication settings, email verification, roles and profile names are preserved, and the importer reads those fields back after execution. Settings people change through ordinary use while an import runs (notification preferences, timezone, custom status, MFA enrollment) are neither changed nor compared. Repeating an unchanged import reuses existing memberships and creates no additional membership notices.
