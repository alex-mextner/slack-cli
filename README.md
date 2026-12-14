# slack-cli

Local migration of Slack history using explicitly granted, read-only user OAuth access, and conversion to native Mattermost bulk-import archives. This is not the official Slack developer CLI.

## Install

Python 3.10+ with uv or pipx. For this private repository, the installing user's GitHub account must have read access; use normal GitHub authentication.

```sh
uv tool install --from git+https://github.com/alex-mextner/slack-cli.git glide-slack-cli
slack-cli --version
```

## Export your own accessible Slack history

1. Run `slack-cli manifest` and create an internal Slack app using the generated manifest at https://api.slack.com/apps. Have the workspace administrator approve the requested user scopes. Install or authorize the app as the person whose accessible conversations are to be migrated.
2. Use the official User OAuth token issued for that authorization. The tool prompts without echoing it, or accepts `SLACK_USER_TOKEN` from the calling environment. It does not read browser sessions, cookies, other applications' credentials or store tokens. Never put credentials in source control or chat messages.
3. Confirm the expected workspace ID and explicitly select the scope:

```sh
slack-cli export --workspace YOUR_WORKSPACE_ID --scope dm --output ./my-dms.zip
slack-cli inspect ./my-dms.zip
# For an authorized full workspace migration, only if approved:
slack-cli export --workspace YOUR_WORKSPACE_ID --scope all --output ./workspace.zip
```

This uses the documented Conversations API, with cursor pagination and rate-limit backoff. It fails closed on API/coverage errors rather than marking a partial ZIP complete. A successful export means the API-visible data returned at the cutoff, not all Slack data ever created. Current version exports text, threads, reactions metadata and file references, not binary files, deleted messages or Canvas contents. It may require an internal app rather than a rate-limited external installation. Output is private, create-only; use a different filename for each run. Do not commit or publicly share real archives.

## Existing-user DM import (operator review)

Danny can supply his own DM archive using an approved private transfer. The server operator prepares a **reviewed** mapping against existing Mattermost accounts, not a client-supplied or guessed mapping. Example with synthetic IDs:

```json
{"workspace_id":"TEXAMPLE1","owner_slack_id":"UOWNER01","users":{"UOWNER01":"owner","UMEMBER1":"member"}}
```

```sh
export SLACK_CLI_CONVERTER_DIR=/path/to/glide-infra/packages/chatapp-slack-import
slack-cli dm-import --archive my-dms.zip --identities reviewed-identities.json --output mattermost-dms.zip
```

The ZIP contains only version, direct_channel and direct_post records. No users, passwords, account creation, team or role changes. An unreviewed participant, wrong workspace/owner, inconsistent threads or native identity collision fails conversion. File references cause failure by default; `--allow-missing-attachments` explicitly permits a **text-only** import with a missing-files receipt. Native reaction actors and file bytes are not restored by this DM-only converter. Historical formatting uses the existing converter's normalization. Keep originals private. Validate and test on a non-production instance before use. Because Mattermost native deduplication is based on rendered body, timestamp, and participants, changed messages/reactions need operator reconciliation; do not blindly replay changed snapshots.

## Full workspace conversion

`slack-cli convert --help` exposes the existing Glide converter. Requires independently verified archive digest, target snapshot, reconciled identity map, public/private channel memberships, attachment manifest and local binaries. This legacy converter targets a fresh private team and is **not** a general incremental import. Group DMs and archived channels require additional policies; it rejects unsupported input rather than widening access. The existing converter remains in `glide-infra/packages/chatapp-slack-import` and is invoked using `SLACK_CLI_CONVERTER_DIR` or its installed executable, whose native acceptance targets Mattermost 12.1.1. See the internal repository README for full operator and native CI procedures.

## Mattermost / ChatApp

The server operator uses the stock privileged mmctl bulk import. Do not grant import privileges to regular users or add a public arbitrary-archive execution endpoint. Use a reviewed, privately transferred archive, verify backup, validate native schema (including validation response contents), import on a staging server, and check ACLs and duplicate behavior. With an already authenticated system-admin mmctl profile:

```sh
mmctl import validate mattermost-dms.zip
mmctl import upload mattermost-dms.zip
mmctl import list available
# use the exact import filename returned by mmctl:
mmctl import process IMPORT_FILENAME --workers 1
mmctl import job show JOB_ID
```

For the existing Glide server deployment, follow its local-mode maintenance procedure and explicit operator authorization. The commands above are not an automatic production deploy. Do not publish messages, mapping, source data, or credentials in this repository.

## Tests

```sh
SLACK_CLI_CONVERTER_DIR=/path/to/glide-infra/packages/chatapp-slack-import PYTHONPATH=src python -m unittest discover -s tests -v
```

All checked-in fixtures are synthetic. No real Slack data is included.
