# Install the portable Slack migration utility

The portable release contains the application wheel. The recipient does **not** need access to the private GitHub repository or a separately installed Python, Git, converter, or mmctl.

## Start on Linux or macOS

1. Receive `glide-slack-cli-0.2.0-portable.zip` or the equivalent `.tar.gz` from the project owner. Extract the complete folder.
2. On macOS, open **Start.command**. On Linux, run **Start.sh**, or open a terminal in the extracted folder and run `sh install.sh`.
3. The installer checks the bundle, installs its private runtime and dependencies, and opens the migration window.

The installer uses no sudo. It does not change system Python or shell startup files. Its default directory is `~/.local/share/glide-slack-cli`; the installed launcher remains usable after deleting the downloaded bundle. A Linux application-menu entry or a macOS application in `~/Applications` is created. If `~/.local/bin/slack-cli` is occupied by an unrelated command, it is preserved and the installer prints the new command's full path.

A short shell launcher verifies the release and starts the Python installer. If no suitable Python is present, it first downloads the pinned standalone interpreter and verifies its SHA256. Installation ownership checks, locking, dependency setup, upgrades, and launch are implemented in Python. The bootstrap interpreter archive is reused for the permanent private runtime; the system Python is not modified.

The initial bootstrap needs an internet connection to GitHub/Astral and PyPI. Slack and Mattermost also require their normal internet access. Four bootstrap targets are included: Linux glibc on x86_64/ARM64 and macOS on Intel/Apple Silicon. The release pins uv 0.13.15, CPython 3.12.15 build 20261021, and Pillow 13.0.0 by SHA256. Windows is not part of this release's installation path.

## Connect accounts

Use **Sign in to Slack** and **Sign in to Mattermost**. The browser opens each service's own authorization page and returns to the local migration window. The application never asks the user to extract a browser cookie, paste an access token, or copy a client secret.

The team's public OAuth application IDs are discovered from:

```text
https://chat.glide.vc/.well-known/glide-slack-cli.json
```

Use **Refresh team settings** to refresh them without reinstalling. Local explicit configuration remains authoritative. If one application has not yet been registered, the interface says so and shows the administrator's one-time setup helper. A real application registration and real provider consent must exist before its login button is ready; the utility does not manufacture an authorization.

For another organization, an operator can supply public application IDs through `slack-cli configure` or the setup panel. The shipped Slack manifest enables user-only PKCE, loopback callbacks, and read permissions for history and files. Mattermost uses a public PKCE application. These applications are registered once for the team; each person then authorizes their own account.

## Export and import

The default export is **My direct messages**. **All accessible history** includes channels and conversations visible to the signed-in Slack account. Attachments, threads, reactions, authors, and timestamps are included where Slack makes them available.

Choose **Prepare migration** to export and inspect the Mattermost plan. An administrator can confirm native import after reviewing the destination, account mapping, and any unavailable files. The matching mmctl version is installed automatically when the native import needs it.

An ordinary Mattermost member receives an operator handoff instead of an administrator action. The archive remains private on the local computer until it is transferred through an authorized route. On the managed server, the existing operator runs:

```sh
sudo "$HOME/.local/bin/slack-cli" server-import /absolute/path/to/slack-archive.zip --team glide-vc
```

The launcher is addressed by path because `sudo` runs commands with its own restricted `secure_path`, which does not include per-user directories; a bare `sudo slack-cli` is "command not found". Your shell expands `$HOME` to the operator's own home before `sudo` starts. Every command this utility prints for the operator uses this form; for a different installation, substitute its absolute path.

That command previews the import and prints its `plan_digest`. After reviewing it, the operator runs the same command with `--execute --plan-digest DIGEST_FROM_THE_PREVIEW`; authors matched to an existing account (a deactivated one too) only by the archive's email also need `--confirm-identity-matches` or an identity map row, people added to private channels that already exist need `--confirm-private-channel-additions`, and existing channels the preview lists in `adoption_candidates` (the leftovers of an interrupted import among them) need `--confirm-channel-adoption` with their channel IDs, or `all`. Running the utility never grants a member administrator privileges.

## Send an archive through existing SSH access

The wizard can transfer a selected completed ZIP through an existing SSH account or configured host alias. Expand **Transfer an archive through existing SSH access**, enter the host, existing account, port, and private server directory, then select **Transfer selected archive**. No server or user is preset for the recipient.

The same operation is available from the CLI:

```sh
slack-cli handoff /absolute/path/to/slack-archive.zip \
  --ssh-host your-existing-server-alias \
  --remote-dir /absolute/private/slack-migration
```

Add `--ssh-user EXISTING_USER` and `--ssh-port PORT` when the existing SSH configuration does not provide them. The utility uses the normal SSH agent/keys, strict `known_hosts`, and no agent forwarding. It does not create keys, accept an unknown host, request a password, or change account privileges.

The receiver needs only the existing Linux shell and GNU core utilities; no server Python installation is required for transfer. It creates a private `0700` leaf directory if its parent already exists, writes the archive with `0600` permissions, checks the received byte count and SHA256, and publishes it without overwriting another file. Repeating the same archive verifies the already present file. An interrupted or conflicting transfer does not replace a completed archive.

The receipt gives the actual server path, verified digest, exact operator preview command, and the separate `--execute` command, which takes the digest printed by that preview. Transfer itself starts no Mattermost import. A member without authorized SSH access can give the archive and portable utility to their existing operator through the organization's approved private route.

## Reopening the application

Opening the application again safely reopens its existing local window. The utility verifies the private instance record, process identity, and authenticated loopback health before reuse. It never closes another process using the port. If a separate CLI login finds a running wizard, it opens that window and directs the user to the provider's connect button.

## Resume and fresh snapshots

**Resume** resumes an unfinished export with the same source account, destination file, and cutoff. **New export** chooses a new unique filename and takes a new snapshot. A completed archive is never silently reused as a new export.

The wizard and CLI display counts, exceptions, and private log paths. Completed-with-exceptions is distinct from complete. Archives and credentials are not written into the source repository.

## Installation options

```sh
sh install.sh --no-launch
sh install.sh --install-dir "$HOME/.local/share/glide-slack-cli" --no-launch
```

For an isolated installation check, add `--no-shortcuts`. Existing exports and account profiles are separate from the installed application. Re-running a newer portable bundle installs a versioned environment and changes the managed launcher only after successful verification.

The portable bundle contains a `SHA256SUMS` file. The project owner also supplies the checksum of the complete release archive. Verify that outer checksum when receiving the release through a new channel.

## Maintainer: build a shareable release

From the reviewed source checkout, run:

```sh
python3 scripts/build_release.py --output-dir /absolute/private/release-directory
```

The builder takes a source snapshot, records the exact Git commit and whether the checkout contains uncommitted changes, builds one wheel, embeds verified runtime metadata, and produces ZIP and tar.gz bundles plus their hashes. Release and installed-tool metadata also include the source snapshot digest. A dirty checkout produces a clearly identified candidate; rebuild the final distributable from the reviewed committed source. To include already registered public app IDs as an offline fallback, pass `--public-config /path/to/public-apps.json`. Only public settings matching the deployment schema are accepted. A later public-registry update is picked up by the installed application without unpacking a new release.

Primary references: [uv installation](https://docs.astral.sh/uv/getting-started/installation/), [uv managed Python](https://docs.astral.sh/uv/guides/install-python/), [uv hash-checked requirements](https://docs.astral.sh/uv/pip/compile/), [Slack public-client PKCE](https://docs.slack.dev/authentication/using-pkce/), and [Mattermost OAuth](https://docs.mattermost.com/developers/integrate/apps/authentication/oauth2).


## Verification performed

The Linux installer was executed from a fresh private directory, then run again. The pinned Python runtime, Pillow, packaged UI assets, command entry point, and upgrade of the earlier owned uv-tool launcher were checked. A real tiny synthetic SSH transfer through the existing operator account verified size, SHA256, private modes, repeated-transfer identity, and refusal to overwrite a conflicting file; that synthetic fixture was removed. No synthetic posts were imported into the live Mattermost server.

A real macOS Intel CI runner completed the fresh installation with Python and uv absent from the installer PATH, then repeated the installation. It verified CPython 3.12.15, Pillow 13.0.0 including PNG encoding, the packaged launcher and private file modes, and the actual Darwin mmctl 12.1.1 executable. The [recorded acceptance run](https://github.com/alex-mextner/slack-cli/actions/runs/49411914294) includes its receipt and logs. The Apple Silicon attempt was not acquired by a runner; GitHub reported macOS ARM64 capacity constraints. Apple Silicon installation is therefore not claimed as natively verified.


## Run the managed server import with your connected account

An operator who is already connected to Mattermost can run the managed import over their existing SSH access. First transfer the completed archive with the setup window or `slack-cli handoff`. The handoff receipt identifies the absolute archive path on the server. Then preview that path from the computer where the operator signed in:

```sh
slack-cli server-import /absolute/server/path/archive.zip \
  --ssh-host your-existing-server-alias \
  --server https://chat.glide.vc
```

Use `--ssh-user root` and `--ssh-port 22222` when those are the authorized operator coordinates; otherwise the normal SSH configuration supplies them. The managed command needs the existing server operator account and an active Mattermost administrator whose identity matches the declared owner. It does not grant administrator access to an ordinary user.

After checking the preview, repeat the same command with `--execute --plan-digest DIGEST_FROM_THE_PREVIEW`. Add `--identities /absolute/server/path/identity-map.json` when reusing an existing migration map. Archive, identity-map and state paths in this mode refer to the server. The explicit SSH host uses existing credentials and known-host verification. No token is placed in process arguments, files or the archive: the utility passes a minimal, bounded credential packet over the encrypted SSH stdin pipe. The server checks the declared public origin, immutable user ID, owner email and administrator role before preflight or maintenance. The borrowed browser login remains connected after success or failure.

The server command finds `slack-cli` on the SSH account's PATH or in its standard user-local installation. A different installation can be selected with `--remote-executable /absolute/path/to/slack-cli`; this avoids reliance on sudo's restricted PATH. Install the received portable bundle for that operator account using its normal installer before the first server import. The installer provides its private Python environment, and the importer uses the managed ChatApp runtime's own mmctl when it is byte-identical to the pinned release for the server's version, and otherwise installs that pinned release, verified against its checksum. Either way the client is settled before ChatApp is stopped. No separate mmctl login is needed.

`--oauth-stdin` is the internal receiver option used by this SSH route. Do not paste tokens or build envelopes manually. Without this option, a command run directly on the managed server keeps the declared owner-password session route; that temporary session is logged out when the operation ends.
